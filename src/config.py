"""Configuração do niahub-agent-pr via variáveis de ambiente."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    discord_token: str
    guild_id: int | None
    lead_user_id: int | None
    lead_role_id: int | None
    azure_pat: str
    azure_api_version: str
    azure_verify_ssl: bool
    anthropic_api_key: str
    anthropic_workspace_id: str | None
    model: str
    full_files_chars: int
    single_pass_chars: int
    chunk_chars: int
    price_in: float
    price_out: float
    price_cache_write: float
    price_cache_read: float
    guidelines_path: str
    profiles_dir: str
    reports_dir: str

    @property
    def lead_mention(self) -> str | None:
        if self.lead_user_id:
            return f"<@{self.lead_user_id}>"
        if self.lead_role_id:
            return f"<@&{self.lead_role_id}>"
        return None


def _opt_int(name: str) -> int | None:
    value = os.environ.get(name, "").strip()
    return int(value) if value else None


def load_settings() -> Settings:
    # override=True: o .env do projeto prevalece sobre variáveis de ambiente
    # herdadas (ex.: uma ANTHROPIC_API_KEY antiga definida no Windows).
    load_dotenv(override=True)

    missing = [
        name
        for name in ("DISCORD_TOKEN", "AZURE_DEVOPS_PAT", "ANTHROPIC_API_KEY")
        if not os.environ.get(name)
    ]
    if missing:
        raise RuntimeError(
            f"Variáveis de ambiente obrigatórias ausentes: {', '.join(missing)}"
        )

    return Settings(
        discord_token=os.environ["DISCORD_TOKEN"],
        guild_id=_opt_int("DISCORD_GUILD_ID"),
        lead_user_id=_opt_int("LEAD_USER_ID"),
        lead_role_id=_opt_int("LEAD_ROLE_ID"),
        azure_pat=os.environ["AZURE_DEVOPS_PAT"],
        # Azure DevOps Server on-premises pode exigir versão menor (ex.: 6.0)
        azure_api_version=os.environ.get("AZURE_API_VERSION", "7.1"),
        # Servidores internos com certificado de CA própria: AZURE_VERIFY_SSL=false
        azure_verify_ssl=os.environ.get("AZURE_VERIFY_SSL", "true").strip().lower()
        not in ("0", "false", "no"),
        anthropic_api_key=os.environ["ANTHROPIC_API_KEY"],
        # Necessário quando a chave é de organização sem workspace vinculado
        anthropic_workspace_id=os.environ.get("ANTHROPIC_WORKSPACE_ID", "").strip()
        or None,
        model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
        # Orçamento para enviar arquivos alterados inteiros (contexto); 0 desliga
        full_files_chars=int(os.environ.get("FULL_FILES_CHARS", "120000")),
        # Diff até este tamanho vai inteiro numa única chamada
        single_pass_chars=int(os.environ.get("SINGLE_PASS_CHARS", "350000")),
        # Acima disso, revisão em partes deste tamanho
        chunk_chars=int(os.environ.get("CHUNK_CHARS", "250000")),
        # Preço por milhão de tokens (padrão: claude-sonnet-5-5, dez/2026).
        # Se trocar de modelo, ajuste nas envs PRICE_*.
        price_in=float(os.environ.get("PRICE_IN_MTOK", "2.00")),
        price_out=float(os.environ.get("PRICE_OUT_MTOK", "10.00")),
        price_cache_write=float(os.environ.get("PRICE_CACHE_WRITE_MTOK", "2.50")),
        price_cache_read=float(os.environ.get("PRICE_CACHE_READ_MTOK", "0.10")),
        guidelines_path=os.environ.get("GUIDELINES_PATH", "REVIEW_GUIDELINES.md"),
        profiles_dir=os.environ.get("PROFILES_DIR", "profiles"),
        reports_dir=os.environ.get("REPORTS_DIR", "reports"),
    )
