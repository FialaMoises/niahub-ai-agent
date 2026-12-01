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
    anthropic_api_key: str
    model: str
    max_files: int
    max_diff_chars: int
    guidelines_path: str
    profiles_dir: str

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
    load_dotenv()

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
        anthropic_api_key=os.environ["ANTHROPIC_API_KEY"],
        model=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
        max_files=int(os.environ.get("MAX_FILES", "40")),
        max_diff_chars=int(os.environ.get("MAX_DIFF_CHARS", "150000")),
        guidelines_path=os.environ.get("GUIDELINES_PATH", "REVIEW_GUIDELINES.md"),
        profiles_dir=os.environ.get("PROFILES_DIR", "profiles"),
    )
