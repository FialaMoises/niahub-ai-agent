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
        lines.append(f"• `{location}` — {issue.description}")
    if len(issues) > len(shown):
        lines.append(f"… e mais {len(issues) - len(shown)} issue(s).")
    return _clip("\n".join(lines), MAX_FIELD)


def build_review_embed(pr: PrDiff, result: ReviewResult) -> discord.Embed:
    if result.approvable:
        title = f"✅ PR #{pr.ref.pr_id} — sem bloqueios"
        color = COLOR_APPROVE
    else:
        title = f"🔎 PR #{pr.ref.pr_id} — precisa de ajustes"
        color = COLOR_CHANGES

    embed = discord.Embed(
        title=_clip(title, 256),
        url=pr.url,
        description=_clip(
            f"**{pr.title}**\n{pr.source_branch} → {pr.target_branch} · "
            f"{len(pr.files)} arquivo(s) no diff\n\n{result.summary}",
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

    embed.set_footer(
        text=f"Autor: {pr.author} · Pré-análise automática — não substitui a revisão humana."
    )
    return embed


def build_oversize_embed(pr: PrDiff, max_files: int) -> discord.Embed:
    return discord.Embed(
        title=f"⚠️ PR #{pr.ref.pr_id} grande demais para revisão confiável",
        url=pr.url,
        description=(
            f"**{pr.title}**\n"
            f"{pr.total_changed_files} arquivo(s) alterado(s) — acima do limite "
            f"configurado ({max_files} arquivos / tamanho máximo de diff).\n\n"
            "Revisar um diff gigante de uma vez degrada a qualidade da análise. "
            "Considere quebrar o PR em partes menores."
        ),
        color=COLOR_WARN,
    )


def build_error_embed(message: str) -> discord.Embed:
    return discord.Embed(
        title="❌ Não consegui revisar esse PR",
        description=_clip(message, 4096),
        color=0xE74C3C,
    )
