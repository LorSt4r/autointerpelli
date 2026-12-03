"""Gestione configurazione da config.yaml e variabili d'ambiente (.env)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ZoneConfig(BaseModel):
    """Configurazione di una zona geografica monitorata."""

    enabled: bool = True
    label: str
    provincia: str
    comune: str | None = None


class ScrapingConfig(BaseModel):
    """Parametri operativi per scraping e schedulazione."""

    concurrency: int = 15
    request_timeout_s: int = 15
    pdf_max_bytes: int = 5_242_880
    scan_interval_minutes: int = 10
    discovery_refresh_days: int = 7
    notify_ambiguous: bool = False


class EnvSettings(BaseSettings):
    """Variabili d'ambiente da .env o environment."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    telegram_bot_token: str = ""
    telegram_chat_ids: str = ""
    admin_chat_id: int | None = None
    heartbeat_url: str = ""
    scan_interval_minutes: int | None = None
    db_path: str = "./data/autointerpelli.db"
    log_level: str = "INFO"
    config_path: str = "config.yaml"

    @field_validator("scan_interval_minutes", "admin_chat_id", mode="before")
    @classmethod
    def _empty_int_to_none(cls, v: Any) -> Any:
        if v == "" or v is None:
            return None
        return int(v)

    def parsed_chat_ids(self) -> list[int]:
        """Converte TELEGRAM_CHAT_IDS (separati da virgola) in lista di interi."""
        if not self.telegram_chat_ids:
            return []
        ids: list[int] = []
        for part in self.telegram_chat_ids.split(","):
            part = part.strip()
            if part:
                ids.append(int(part))
        return ids


class AppConfig(BaseModel):
    """Configurazione applicativa completa."""

    target_classes: list[str] = Field(default_factory=lambda: ["EEEE", "ADEE", "A011", "A012", "ADSS"])
    zones: dict[str, ZoneConfig] = Field(default_factory=dict)
    mim_dataset_url: str
    mim_catalog_url: str
    scraping: ScrapingConfig = Field(default_factory=ScrapingConfig)
    school_url_overrides: dict[str, str] = Field(default_factory=dict)

    @field_validator("school_url_overrides", mode="before")
    @classmethod
    def _normalize_overrides(cls, v: Any) -> dict[str, str]:
        if not v or not isinstance(v, dict):
            return {}
        return {str(k).strip().upper(): str(val).strip() for k, val in v.items() if str(k).strip() and str(val).strip()}

    # Campi derivati da EnvSettings
    telegram_bot_token: str = ""
    telegram_chat_ids: list[int] = Field(default_factory=list)
    admin_chat_id: int | None = None
    heartbeat_url: str = ""
    db_path: Path = Path("./data/autointerpelli.db")
    log_level: str = "INFO"

    def active_zone_keys(self) -> list[str]:
        """Restituisce le chiavi delle zone abilitate."""
        return [k for k, z in self.zones.items() if z.enabled]


def load_config(config_file: str | Path | None = None) -> AppConfig:
    """Carica config.yaml e sovrascrive i parametri runtime da .env."""
    env = EnvSettings()
    path = Path(config_file or env.config_path)
    raw: dict[str, Any] = {}
    if path.exists():
        with path.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}

    scraping_raw = raw.get("scraping") or {}
    if env.scan_interval_minutes is not None:
        scraping_raw["scan_interval_minutes"] = env.scan_interval_minutes
    raw["scraping"] = scraping_raw

    raw["telegram_bot_token"] = env.telegram_bot_token.strip()
    raw["telegram_chat_ids"] = env.parsed_chat_ids()
    raw["admin_chat_id"] = env.admin_chat_id
    raw["heartbeat_url"] = env.heartbeat_url.strip().rstrip("/")
    raw["db_path"] = Path(env.db_path)
    raw["log_level"] = env.log_level.upper()
    return AppConfig(**raw)
