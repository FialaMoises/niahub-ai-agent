"""Formatação dos resultados de revisão como embeds do Discord."""
from __future__ import annotations

import discord

from .azure_devops import PrDiff
from .reviewer import ReviewResult

COLOR_APPROVE = 0x2ECC71
COLOR_CHANGES = 0xE67E22
COLOR_WARN = 0xF1C40F

SEVERITY_LABELS = {
    "alta": "🔴 Alta",
    "media": "🟠 Média",
    "baixa": "🟡 Baixa",
}

MAX_FIELD = 1024
MAX_ISSUES_PER_SEVERITY = 6


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _format_issues(issues) -> str:
    shown = issues[:MAX_ISSUES_PER_SEVERITY]
    lines = []
    for issue in shown:
        location = issue.file + (f":{issue.line}" if issue.line else "")
        line = f"• `{location}` — {issue.description}"
        if issue.suggestion:
            line += f"\n　↳ 💡 {issue.suggestion}"
        lines.append(line)
    if len(issues) > len(shown):
        lines.append(f"… e mais {len(issues) - len(shown)} issue(s).")
    return _clip("\n".join(lines), MAX_FIELD)


def build_review_embed(
    pr: PrDiff, result: ReviewResult, cached: bool = False
) -> discord.Embed:
    if result.verdict == "approve":
        title = f"✅ PR #{pr.ref.pr_id} — sem bloqueios"
        color = COLOR_APPROVE
    elif result.verdict == "approve_with_notes":
        title = f"🟡 PR #{pr.ref.pr_id} — aprovável com ressalvas"
        color = COLOR_WARN
    else:
        title = f"🔎 PR #{pr.ref.pr_id} — precisa de ajustes"
        color = COLOR_CHANGES

    scope = (
        f"{len(pr.files)} arquivo(s) alterado(s) desde a última revisão"
        if result.incremental
        else f"{len(pr.files)} arquivo(s) no diff"
    )
    status_line = (
        f"\n🔁 Re-revisão: ✅ {result.resolved_count} resolvida(s) · "
        f"⏳ {result.pending_count} pendente(s) · 🆕 {result.new_count} nova(s)\n"
        if result.incremental
        else "\n"
    )
    embed = discord.Embed(
        title=_clip(title, 256),
        url=pr.url,
        description=_clip(
            f"**{pr.title}**\n{pr.source_branch} → {pr.target_branch} · "
            f"{scope}\n{status_line}\n{result.summary}",
            4096,
        ),
        color=color,
    )

    for severity in ("alta", "media", "baixa"):
        issues = result.issues_by_severity(severity)
        if issues:
            embed.add_field(
                name=f"{SEVERITY_LABELS[severity]} ({len(issues)})",
                value=_format_issues(issues),
                inline=False,
            )

    if not result.issues:
        embed.add_field(
            name="Issues", value="Nenhum problema encontrado.", inline=False
        )

    footer = f"Autor: {pr.author} · Pré-análise automática — não substitui a revisão humana."
    if result.cost_usd:
        tokens_in = (
            result.input_tokens + result.cache_write_tokens + result.cache_read_tokens
        )
        footer += (
            f"\nCusto: US$ {result.cost_usd:.4f}"
            f" · {tokens_in / 1000:.1f}k tokens entrada"
            f" / {result.output_tokens / 1000:.1f}k saída"
        )
        if result.parts > 1:
            footer += f" · {result.parts} partes"
    if cached:
        footer += " · Resultado recente reutilizado (sem novo custo)."
    embed.set_footer(text=footer)
    return embed


def build_progress_embed(pr: PrDiff, parts: int) -> discord.Embed:
    return discord.Embed(
        title=f"⏳ PR #{pr.ref.pr_id} é grande — revisando em {parts} partes",
        url=pr.url,
        description=(
            f"**{pr.title}**\n{len(pr.files)} arquivo(s) alterado(s). "
            "A revisão completa pode levar alguns minutos; o resultado "
            "consolidado sai aqui quando terminar."
        ),
        color=COLOR_WARN,
    )


def build_error_embed(message: str) -> discord.Embed:
    return discord.Embed(
        title="❌ Não consegui revisar esse PR",
        description=_clip(message, 4096),
        color=0xE74C3C,
    )
