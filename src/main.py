"""niahub-agent-pr — bot Discord que pré-revisa PRs do Azure DevOps com Claude."""
from __future__ import annotations

import asyncio
import logging
import time

import discord
import httpx
from discord import app_commands

from .azure_devops import AzureDevOpsClient, PrDiff, PrUrlError, parse_pr_url
from .config import load_settings
from .formatter import build_error_embed, build_progress_embed, build_review_embed
from .report import (
    find_latest_report,
    load_state,
    pr_id_from_embed_title,
    result_from_state,
    save_report,
    save_state,
)
from .reviewer import PrReviewer, ReviewResult

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
# httpx/httpcore logam cada request com a URL completa (inclusive query strings);
# em WARNING o terminal fica limpo e sem detalhes de API.
for noisy in ("httpx", "httpcore", "httpx2"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("niahub-agent-pr")

settings = load_settings()
azure = AzureDevOpsClient(
    settings.azure_pat,
    api_version=settings.azure_api_version,
    verify_ssl=settings.azure_verify_ssl,
)
reviewer = PrReviewer(
    api_key=settings.anthropic_api_key,
    model=settings.model,
    guidelines_path=settings.guidelines_path,
    profiles_dir=settings.profiles_dir,
    workspace_id=settings.anthropic_workspace_id,
    full_files_chars=settings.full_files_chars,
    single_pass_chars=settings.single_pass_chars,
    chunk_chars=settings.chunk_chars,
    price_in=settings.price_in,
    price_out=settings.price_out,
    price_cache_write=settings.price_cache_write,
    price_cache_read=settings.price_cache_read,
)

# Robustez: uma revisão por vez (evita rate limit), nada de revisar o mesmo PR
# duas vezes em paralelo, e cache curto por iteration (re-/review do mesmo PR
# sem mudanças reaproveita o resultado em vez de gastar outra chamada).
REVIEW_TIMEOUT_S = 240  # por parte; PRs em N partes ganham N× (teto 30 min)
CACHE_TTL_S = 300
_review_gate = asyncio.Semaphore(1)
_inflight: set[tuple[str, str, int]] = set()
_cache: dict[tuple[str, str, int], tuple[float, int, ReviewResult]] = {}


class NotifyLeadView(discord.ui.View):
    """Botão persistente para pingar o líder a partir de qualquer revisão."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="📨 Avisar o líder",
        style=discord.ButtonStyle.secondary,
        custom_id="niahub:notify_lead",
    )
    async def notify(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not settings.lead_mention:
            await interaction.response.send_message(
                "Nenhum líder configurado (defina LEAD_USER_ID ou LEAD_ROLE_ID).",
                ephemeral=True,
            )
            return
        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        title = embed.title if embed and embed.title else "uma revisão"
        link = f" — <{embed.url}>" if embed and embed.url else ""
        await interaction.response.send_message(
            f"{settings.lead_mention} {interaction.user.mention} pediu sua "
            f"atenção para **{title}**{link}"
        )

    @discord.ui.button(
        label="📄 Baixar relatório",
        style=discord.ButtonStyle.secondary,
        custom_id="niahub:download_md",
    )
    async def download(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        pr_id = pr_id_from_embed_title(embed.title if embed else None)
        report = find_latest_report(settings.reports_dir, pr_id) if pr_id else None
        if report is None:
            await interaction.response.send_message(
                "Não encontrei o relatório desse PR no disco — rode o "
                "`/review` de novo para gerá-lo.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            file=discord.File(report), ephemeral=True
        )


class ReviewBot(discord.Client):
    def __init__(self) -> None:
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        self.add_view(NotifyLeadView())  # botão sobrevive a restarts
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


async def _send(
    interaction: discord.Interaction, **kwargs
) -> discord.Message | None:
    """followup.send com fallback para o canal (token de interação expira em 15min)."""
    try:
        return await interaction.followup.send(**kwargs, wait=True)
    except discord.HTTPException:
        channel = interaction.channel
        if channel is not None:
            return await channel.send(**kwargs)
        return None


async def _deliver(
    interaction: discord.Interaction, pr: PrDiff, embed: discord.Embed
) -> discord.Thread | None:
    """Publica o resultado numa thread por PR (criando-a se preciso).

    Retorna a thread usada, ou None quando a resposta foi direto no canal
    (ex.: comando rodado dentro de uma thread ou DM).
    """
    channel = interaction.channel
    prefix = f"PR #{pr.ref.pr_id} —"
    thread_name = f"{prefix} {pr.title}"[:95] or prefix

    view = NotifyLeadView()

    if isinstance(channel, discord.TextChannel):
        existing = next(
            (t for t in channel.threads if t.name.startswith(prefix)), None
        )
        if existing:
            await existing.send(embed=embed, view=view)
            await _send(
                interaction, content=f"🔁 Nova revisão publicada em {existing.mention}."
            )
            return existing
        message = await _send(interaction, embed=embed, view=view)
        if message is None:
            return None
        try:
            # Pelo canal (mensagens de followup não carregam info do guild).
            return await channel.create_thread(name=thread_name, message=message)
        except Exception:
            log.warning(
                "Não consegui criar thread para o PR #%s (permissões?); "
                "resultado já está no canal.",
                pr.ref.pr_id,
                exc_info=True,
            )
            return None

    await _send(interaction, embed=embed, view=view)
    return channel if isinstance(channel, discord.Thread) else None


@bot.tree.command(
    name="review",
    description="Pré-revisa um Pull Request do Azure DevOps com IA",
)
@app_commands.describe(
    link="URL do PR (…/_git/repo/pullrequest/123)",
    avisar_lider="Avisar o líder automaticamente se o PR for aprovável (padrão: sim)",
)
async def review_command(
    interaction: discord.Interaction, link: str, avisar_lider: bool = True
) -> None:
    try:
        ref = parse_pr_url(link)
    except PrUrlError as exc:
        await interaction.response.send_message(str(exc), ephemeral=True)
        return

    key = (ref.base_url.lower(), ref.repo.lower(), ref.pr_id)
    if key in _inflight:
        await interaction.response.send_message(
            f"Já existe uma revisão em andamento para o PR #{ref.pr_id} — "
            "aguarde o resultado.",
            ephemeral=True,
        )
        return

    # A revisão demora mais que os 3s do Discord — defer obrigatório.
    await interaction.response.defer(thinking=True)
    _inflight.add(key)
    try:
        state = load_state(settings.reports_dir, ref.pr_id)
        try:
            pr = await azure.fetch_pr_diff(
                ref,
                since_iteration=state["iteration_id"] if state else None,
            )
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (401, 403):
                msg = (
                    "Acesso negado no Azure DevOps — confira o PAT e o escopo "
                    "Code (Read)."
                )
            elif status == 404:
                msg = "PR, repositório ou projeto não encontrado no Azure DevOps."
            else:
                msg = f"Erro {status} na API do Azure DevOps."
            await interaction.followup.send(embed=build_error_embed(msg))
            return
        except httpx.HTTPError as exc:
            await interaction.followup.send(
                embed=build_error_embed(
                    "Não consegui falar com o Azure DevOps "
                    f"({type(exc).__name__}). VPN ativa?"
                )
            )
            return
        except Exception:
            log.exception("Falha ao montar o diff do PR %s", link)
            await interaction.followup.send(
                embed=build_error_embed(
                    "Erro inesperado ao buscar o PR. Veja os logs."
                )
            )
            return

        incremental = state is not None and pr.delta_from_iteration is not None
        unchanged = state is not None and pr.iteration_id == state["iteration_id"]

        if not pr.files and not unchanged and not incremental:
            await interaction.followup.send(
                embed=build_error_embed(
                    "Nenhuma mudança textual encontrada nesse PR "
                    "(só binários/vazios?)."
                )
            )
            return

        # Reuso de resultado: mesma iteration já revisada (estado em disco ou
        # cache em memória) → sem nova chamada à API.
        cached = False
        entry = _cache.get(key)
        if unchanged or (incremental and not pr.files):
            result = result_from_state(state)
            cached = True
        elif (
            entry
            and entry[1] == pr.iteration_id
            and time.monotonic() - entry[0] < CACHE_TTL_S
        ):
            result = entry[2]
            cached = True
        elif incremental:
            try:
                async with _review_gate:
                    result = await asyncio.wait_for(
                        reviewer.review_incremental(pr, state.get("issues", [])),
                        timeout=REVIEW_TIMEOUT_S,
                    )
            except asyncio.TimeoutError:
                await _send(
                    interaction,
                    embed=build_error_embed(
                        f"A re-revisão excedeu o tempo limite ({REVIEW_TIMEOUT_S}s)."
                    ),
                )
                return
            except Exception:
                log.exception("Falha na re-revisão do PR %s", link)
                await _send(
                    interaction,
                    embed=build_error_embed(
                        "A re-revisão falhou. Veja os logs."
                    ),
                )
                return
            _cache[key] = (time.monotonic(), pr.iteration_id, result)
        else:
            parts = reviewer.estimate_parts(pr)
            if parts > 1:
                await interaction.followup.send(
                    embed=build_progress_embed(pr, parts)
                )
            timeout = min(REVIEW_TIMEOUT_S * parts, 1800)
            try:
                async with _review_gate:
                    result = await asyncio.wait_for(
                        reviewer.review(pr), timeout=timeout
                    )
            except asyncio.TimeoutError:
                await _send(
                    interaction,
                    embed=build_error_embed(
                        f"A revisão excedeu o tempo limite ({timeout}s). "
                        "Tente de novo; se persistir, me avise."
                    ),
                )
                return
            except Exception as exc:
                log.exception("Falha na revisão do PR %s", link)
                await interaction.followup.send(
                    embed=build_error_embed(
                        f"A revisão falhou ({type(exc).__name__}). Veja os logs."
                    )
                )
                return
            _cache[key] = (time.monotonic(), pr.iteration_id, result)

        if not cached:
            try:
                save_report(pr, result, settings.reports_dir)
                save_state(pr, result, settings.reports_dir)
            except OSError:
                log.exception("Não consegui gravar relatório/estado")

        embed = build_review_embed(pr, result, cached=cached)
        thread = await _deliver(interaction, pr, embed)

        if (
            result.approvable
            and settings.lead_mention
            and not cached
            and avisar_lider
        ):
            notes = (
                f" com {len(result.issues)} ressalva(s) leve(s)"
                if result.verdict == "approve_with_notes"
                else ""
            )
            ping = (
                f"{settings.lead_mention} o PR [#{ref.pr_id} — {pr.title}]"
                f"(<{pr.url}>) de {pr.author} passou na pré-análise{notes} "
                f"({len(pr.files)} arquivo(s)). Pronto para a sua revisão final. 👆"
            )
            if thread:
                await thread.send(ping)
            else:
                await _send(interaction, content=ping)
    finally:
        _inflight.discard(key)


def run() -> None:
    bot.run(settings.discord_token)


if __name__ == "__main__":
    run()
