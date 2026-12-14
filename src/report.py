"""Relatório em Markdown e estado persistente por PR (revisão incremental)."""
from __future__ import annotations

import json
import re
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .azure_devops import PrDiff
from .reviewer import Issue, ReviewResult

VERDICT_LABELS = {
    "approve": "✅ Sem bloqueios",
    "approve_with_notes": "🟡 Aprovável com ressalvas",
    "needs_changes": "🔎 Precisa de ajustes",
}
SEVERITY_LABELS = {"alta": "🔴 Alta", "media": "🟠 Média", "baixa": "🟡 Baixa"}


def build_markdown_report(pr: PrDiff, result: ReviewResult) -> str:
    lines = [
        f"# Revisão do PR #{pr.ref.pr_id} — {pr.title}",
        "",
        f"- **Repositório:** {pr.ref.repo}",
        f"- **Branch:** `{pr.source_branch}` → `{pr.target_branch}`",
        f"- **Autor:** {pr.author}",
        f"- **Arquivos no diff:** {len(pr.files)}",
        f"- **Revisado em:** {datetime.now():%d/%m/%Y %H:%M}",
        f"- **Veredito:** {VERDICT_LABELS.get(result.verdict, result.verdict)}",
        f"- **Link:** {pr.url}",
    ]
    if result.cost_usd:
        tokens_in = (
            result.input_tokens + result.cache_write_tokens + result.cache_read_tokens
        )
        lines.append(
            f"- **Custo:** US$ {result.cost_usd:.4f} "
            f"({tokens_in:,} tokens entrada / {result.output_tokens:,} saída"
            + (f", {result.parts} partes" if result.parts > 1 else "")
            + ")"
        )
    if result.incremental:
        lines.append(
            f"- **Re-revisão incremental:** ✅ {result.resolved_count} "
            f"resolvida(s) · ⏳ {result.pending_count} pendente(s) · "
            f"🆕 {result.new_count} nova(s)"
        )
    lines += ["", "## Resumo", "", result.summary or "—", ""]

    lines.append(f"## Issues ({len(result.issues)})")
    if not result.issues:
        lines += ["", "Nenhum problema encontrado."]
    for severity in ("alta", "media", "baixa"):
        issues = result.issues_by_severity(severity)
        if not issues:
            continue
        lines += ["", f"### {SEVERITY_LABELS[severity]} ({len(issues)})"]
        for n, issue in enumerate(issues, start=1):
            location = issue.file + (f":{issue.line}" if issue.line else "")
            lines += ["", f"#### {n}. `{location}`", "", issue.description]
            if issue.suggestion:
                lines += ["", f"**💡 Sugestão:** {issue.suggestion}"]
    if pr.skipped:
        lines += ["", "## Arquivos não analisados (binários/vazios)", ""]
        lines += [f"- {s}" for s in pr.skipped]
    lines += [
        "",
        "---",
        "_Pré-análise automática (niahub-agent-pr) — não substitui a revisão humana._",
        "",
    ]
    return "\n".join(lines)


def save_report(pr: PrDiff, result: ReviewResult, reports_dir: str) -> Path:
    """Grava o relatório em <reports_dir>/pr-<id>-it<iteration>.md e retorna o caminho."""
    directory = Path(reports_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"pr-{pr.ref.pr_id}-it{pr.iteration_id}.md"
    path.write_text(build_markdown_report(pr, result), encoding="utf-8")
    return path


def find_latest_report(reports_dir: str, pr_id: int) -> Path | None:
    files = sorted(
        Path(reports_dir).glob(f"pr-{pr_id}-*.md"),
        key=lambda p: p.stat().st_mtime,
    )
    return files[-1] if files else None


def pr_id_from_embed_title(title: str | None) -> int | None:
    match = re.search(r"PR #(\d+)", title or "")
    return int(match.group(1)) if match else None


# --- Estado por PR: base da revisão incremental ---

def _state_path(reports_dir: str, pr_id: int) -> Path:
    return Path(reports_dir) / f"pr-{pr_id}-state.json"


def save_state(pr: PrDiff, result: ReviewResult, reports_dir: str) -> None:
    """Grava a iteration revisada e as issues abertas, para o próximo re-review."""
    directory = Path(reports_dir)
    directory.mkdir(parents=True, exist_ok=True)
    state = {
        "iteration_id": pr.iteration_id,
        "reviewed_at": datetime.now().isoformat(timespec="seconds"),
        "verdict": result.verdict,
        "summary": result.summary,
        "issues": [asdict(i) for i in result.issues],
    }
    _state_path(reports_dir, pr.ref.pr_id).write_text(
        json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8"
    )


def load_state(reports_dir: str, pr_id: int) -> dict | None:
    path = _state_path(reports_dir, pr_id)
    if not path.is_file():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) and "iteration_id" in state else None
    except (json.JSONDecodeError, OSError):
        return None


def result_from_state(state: dict) -> ReviewResult:
    """Reconstrói o resultado salvo (PR sem mudanças desde a última revisão)."""
    issues = []
    for raw in state.get("issues", []):
        if isinstance(raw, dict):
            issues.append(
                Issue(
                    severity=raw.get("severity", "media"),
                    file=raw.get("file", "?"),
                    line=raw.get("line"),
                    description=raw.get("description", ""),
                    suggestion=raw.get("suggestion"),
                )
            )
    return ReviewResult(
        verdict=state.get("verdict", "needs_changes"),
        summary=state.get("summary", ""),
        issues=issues,
    )
