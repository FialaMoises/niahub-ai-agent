"""niahub-agent-pr — bot Discord que pré-revisa PRs do Azure DevOps com Claude."""
from __future__ import annotations

import logging

import discord
import httpx
from discord import app_commands

from .azure_devops import AzureDevOpsClient, PrUrlError, parse_pr_url
from .config import load_settings
from .formatter import build_error_embed, build_oversize_embed, build_review_embed
from .reviewer import PrReviewer

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("niahub-agent-pr")

settings = load_settings()
azure = AzureDevOpsClient(settings.azure_pat)
reviewer = PrReviewer(
    api_key=settings.anthropic_api_key,
    model=settings.model,
    guidelines_path=settings.guidelines_path,
    profiles_dir=settings.profiles_dir,
)


class ReviewBot(discord.Client):
    def __init__(self) -> None:
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        if settings.guild_id:
            guild = discord.Object(id=settings.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Slash commands sincronizados no guild %s", settings.guild_id)
        else:
            await self.tree.sync()
            log.info("Slash commands sincronizados globalmente (pode levar ~1h)")


bot = ReviewBot()


@bot.event
async def on_ready() -> None:
    log.info("Conectado como %s", bot.user)


@bot.tree.command(
    name="review",
    description="Pré-revisa um Pull Request do Azure DevOps com IA",
)
@app_commands.describe(link="URL do PR (dev.azure.com/.../pullrequest/123)")
async def review_command(interaction: discord.Interaction, link: str) -> None:
    try:
        ref = parse_pr_url(link)
    except PrUrlError as exc:
        await interaction.response.send_message(str(exc), ephemeral=True)
        return

    # A revisão demora mais que os 3s do Discord — defer obrigatório.
    await interaction.response.defer(thinking=True)

    try:
        pr = await azure.fetch_pr_diff(
            ref, max_files=settings.max_files, max_diff_chars=settings.max_diff_chars
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (401, 403):
            msg = "Acesso negado no Azure DevOps — confira o PAT e o escopo Code (Read)."
        elif status == 404:
            msg = "PR, repositório ou projeto não encontrado no Azure DevOps."
        else:
            msg = f"Erro {status} na API do Azure DevOps."
        await interaction.followup.send(embed=build_error_embed(msg))
        return
    except Exception:
        log.exception("Falha ao montar o diff do PR %s", link)
        await interaction.followup.send(
            embed=build_error_embed("Erro inesperado ao buscar o PR. Veja os logs.")
        )
        return

    if pr.over_limit:
        await interaction.followup.send(embed=build_oversize_embed(pr, settings.max_files))
        return

    if not pr.files:
        await interaction.followup.send(
            embed=build_error_embed(
                "Nenhuma mudança textual encontrada nesse PR (só binários/vazios?)."
            )
        )
        return

    try:
        result = await reviewer.review(pr)
    except Exception:
        log.exception("Falha na revisão do PR %s", link)
        await interaction.followup.send(
            embed=build_error_embed("A revisão falhou (API da Anthropic). Veja os logs.")
        )
        return

    await interaction.followup.send(embed=build_review_embed(pr, result))

    if result.approvable and settings.lead_mention:
        await interaction.followup.send(
            f"{settings.lead_mention} o PR [#{ref.pr_id} — {pr.title}](<{pr.url}>) "
            f"de {pr.author} passou na pré-análise ({len(pr.files)} arquivo(s)). "
            "Pronto para a sua revisão final. 👆"
        )


def run() -> None:
    bot.run(settings.discord_token)


if __name__ == "__main__":
    run()
