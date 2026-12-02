"""Modelli dati condivisi tra discovery, collector, database e notificatore."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class School:
    """Istituto scolastico monitorato."""

    code: str
    name: str
    provincia: str
    comune: str
    zone_key: str
    school_types: list[str] = field(default_factory=list)
    website_url: str = ""
    argo_cod_cli: str = ""
    spaggiari_albo_url: str = ""
    nuvola_url: str = ""
    wp_api_url: str = ""
    interpelli_url: str = ""
    extra_urls: list[str] = field(default_factory=list)
    connectors: list[str] = field(default_factory=list)
    last_discovered_at: str = ""
    last_ok_at: str = ""
    consecutive_errors: int = 0
    last_error: str = ""


@dataclass(slots=True)
class RawNotice:
    """Avviso grezzo estratto da una fonte prima dell'arricchimento e del filtro."""

    source_type: str  # argo_albo | spaggiari_albo | nuvola_albo | wordpress | generic_html | ust_torino | ust_trapani
    source_id: str
    title: str
    url: str
    school_code: str = ""
    school_name: str = ""
    comune: str = ""
    provincia: str = ""
    zone_key: str = ""
    published_at: str = ""
    snippet: str = ""
    detail_text: str = ""
    pdf_urls: list[str] = field(default_factory=list)
    page_links: list[str] = field(default_factory=list)
    deadline_hint: str = ""
    extra_metadata: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class EnrichedNotice:
    """Avviso validato, filtrato ed arricchito pronto per DB e Telegram."""

    source_type: str
    source_id: str
    school_code: str
    school_name: str
    comune: str
    provincia: str
    zone_key: str
    title: str
    url: str
    dedup_key: str
    published_at: str = ""
    published_date: str = ""
    deadline: str = ""
    deadline_dt: str = ""
    hours_info: str = ""
    apply_url: str = ""
    matched_classes: list[str] = field(default_factory=list)
    snippet: str = ""
    first_seen_at: str = ""
    notified_at: str = ""
    db_id: int | None = None


@dataclass(slots=True)
class DiscoveryStats:
    """Statistiche del processo di discovery scuole dal dataset MIM."""

    total_by_zone: dict[str, int] = field(default_factory=dict)
    with_website_by_zone: dict[str, int] = field(default_factory=dict)
    connectors_count: dict[str, int] = field(default_factory=dict)
    unreachable_count: int = 0
    duration_s: float = 0.0


@dataclass(slots=True)
class ScanStats:
    """Statistiche di una scansione completa."""

    started_at: str = ""
    finished_at: str = ""
    duration_s: float = 0.0
    schools_scanned: int = 0
    schools_errors: int = 0
    ust_sources_scanned: int = 0
    ust_errors: int = 0
    raw_items_seen: int = 0
    candidates_checked: int = 0
    matched_total: int = 0
    new_stored: int = 0
    deduplicated: int = 0
    first_run: bool = False
