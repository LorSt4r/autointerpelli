"""Discovery automatica degli istituti scolastici da Open Data MIM e rilevamento connettori."""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
import time
from urllib.parse import urljoin

import httpx

from autointerpelli.collectors.base import (
    base_origin,
    create_async_client,
    domain_fallback_urls,
    make_soup,
    safe_get,
    sanitize_school_url,
)
from autointerpelli.config import AppConfig
from autointerpelli.db import Database, utc_now_iso
from autointerpelli.models import DiscoveryStats, School

logger = logging.getLogger(__name__)

RELEVANT_SCHOOL_KEYWORDS: tuple[str, ...] = (
    "PRIMARIA",
    "COMPRENSIVO",
    "DIREZIONE DIDATTICA",
    "LICEO",
    "TECNICO",
    "PROFESSIONALE",
    "ISTITUTO SUPERIORE",
    "IST SUPERIORE",
    "MAGISTRALE",
    "ARTE",
    "CLASSICO",
    "SCIENTIFICO",
    "OMNICOMPRENSIVO",
)

_ARGO_CODCLI_RE = re.compile(
    r"(?:albipretorionline\.com/|codcli=|customerCode=)([A-Z]{2}\d{4,6})"
    r"|https?://([A-Z]{2}\d{4,6})\.scuolanext\.info",
    re.I,
)
_NUVOLA_RE = re.compile(
    r"https?://nuvola\.madisoft\.it/bacheca-digitale/[^\s\"'<>]+",
    re.I,
)


def parse_mim_csv(csv_text: str, config: AppConfig) -> list[School]:
    """Analizza il CSV SCUANAGRAFESTAT e restituisce istituti unici filtrati per le zone configurate."""
    reader = csv.DictReader(io.StringIO(csv_text))
    by_code: dict[str, School] = {}
    sede_url: dict[str, str] = {}
    candidate_urls: dict[str, list[str]] = {}

    for row in reader:
        prov = (row.get("PROVINCIA") or "").strip().upper()
        comune = (row.get("DESCRIZIONECOMUNE") or "").strip().upper()
        tipo = (row.get("DESCRIZIONETIPOLOGIAGRADOISTRUZIONESCUOLA") or "").strip().upper()
        ist_code = (row.get("CODICEISTITUTORIFERIMENTO") or "").strip().upper()
        cod_scuola = (row.get("CODICESCUOLA") or "").strip().upper()
        if not ist_code:
            continue

        if not any(k in tipo for k in RELEVANT_SCHOOL_KEYWORDS):
            continue

        matched_zone: str | None = None
        for zone_key, zcfg in config.zones.items():
            if not zcfg.enabled:
                continue
            if prov != zcfg.provincia.upper():
                continue
            if zcfg.comune and comune != zcfg.comune.upper():
                continue
            matched_zone = zone_key
            break

        if not matched_zone:
            continue

        sito = sanitize_school_url(row.get("SITOWEBSCUOLA") or "")
        nome = (
            row.get("DENOMINAZIONEISTITUTORIFERIMENTO")
            or row.get("DENOMINAZIONESCUOLA")
            or ist_code
        ).strip()

        if ist_code not in by_code:
            by_code[ist_code] = School(
                code=ist_code,
                name=nome,
                provincia=prov,
                comune=comune,
                zone_key=matched_zone,
                school_types=[tipo] if tipo else [],
                website_url=sito,
            )
            candidate_urls[ist_code] = []
        else:
            existing = by_code[ist_code]
            if tipo and tipo not in existing.school_types:
                existing.school_types.append(tipo)

        if sito:
            if cod_scuola == ist_code and ist_code not in sede_url:
                sede_url[ist_code] = sito
            cands = candidate_urls[ist_code]
            if sito not in cands:
                cands.append(sito)
            origin = base_origin(sito)
            if origin not in cands:
                cands.append(origin)

    # Ordina i candidati mettendo al primo posto eventuali override manuali, poi la sede centrale, poi i domini .edu.it
    for ist_code, school in by_code.items():
        cands = candidate_urls.get(ist_code, [])
        primary = sede_url.get(ist_code, "")
        override_raw = config.school_url_overrides.get(ist_code, "")
        override_url = sanitize_school_url(override_raw) if override_raw else ""
        ordered: list[str] = []
        if override_url:
            ordered.append(override_url)
            o_origin = base_origin(override_url)
            if o_origin not in ordered:
                ordered.append(o_origin)
        if primary:
            ordered.append(primary)
            p_origin = base_origin(primary)
            if p_origin not in ordered:
                ordered.append(p_origin)
        for u in cands:
            if ".edu.it" in u.lower() and u not in ordered:
                ordered.append(u)
        for u in cands:
            if u not in ordered:
                ordered.append(u)

        if ordered:
            school.website_url = ordered[0]
            school.extra_urls = ordered[1:5]

    return list(by_code.values())


async def _fetch_mim_csv(client: httpx.AsyncClient, config: AppConfig) -> str:
    """Scarica il CSV MIM dall'URL configurato con fallback sul catalogo Open Data."""
    resp = await safe_get(client, config.mim_dataset_url, retries=1)
    if resp and resp.status_code == 200 and "CODICEISTITUTORIFERIMENTO" in resp.text[:2000]:
        return resp.text

    logger.warning("URL CSV MIM primario non disponibile (%s), provo discovery dal catalogo...", config.mim_dataset_url)
    cat_resp = await safe_get(client, config.mim_catalog_url, retries=1)
    if not cat_resp or cat_resp.status_code != 200:
        raise RuntimeError("Impossibile scaricare il dataset anagrafico MIM delle scuole.")

    matches = re.findall(r"SCUANAGRAFESTAT\d+\.csv", cat_resp.text)
    if not matches:
        raise RuntimeError("Nessun file SCUANAGRAFESTAT*.csv trovato nel catalogo MIM.")

    latest_csv = sorted(set(matches), reverse=True)[0]
    fallback_url = urljoin(config.mim_catalog_url, latest_csv)
    resp2 = await safe_get(client, fallback_url, retries=1)
    if not resp2 or resp2.status_code != 200:
        raise RuntimeError(f"Download fallito per {fallback_url}")
    return resp2.text


def _detect_signals_in_html(html: str, page_url: str) -> dict[str, object]:
    """Estrae segnali di piattaforma (Argo, Spaggiari, Nuvola, WP, link interpelli/albo) da HTML."""
    signals: dict[str, object] = {
        "argo_cod_cli": "",
        "spaggiari_albo_url": "",
        "nuvola_url": "",
        "is_wp": False,
        "interpelli_url": "",
        "albo_subpages": [],
    }

    m_argo = _ARGO_CODCLI_RE.search(html)
    if m_argo:
        signals["argo_cod_cli"] = (m_argo.group(1) or m_argo.group(2)).upper()

    m_nuv = _NUVOLA_RE.search(html)
    if m_nuv:
        signals["nuvola_url"] = m_nuv.group(0).rstrip(".,;\"'")

    low = html.lower()
    if "wp-json" in low or "wp-content" in low:
        signals["is_wp"] = True

    soup = make_soup(html)
    albo_priority: list[str] = []
    other_subpages: list[str] = []
    is_spaggiari_site = "spaggiari.eu" in low or "cdn-image.spaggiari.eu" in low

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        abs_url = urljoin(page_url, href).split("#")[0]
        txt = " ".join(a.get_text(" ", strip=True).split()).lower()
        hlow = abs_url.lower()

        if not signals["interpelli_url"] and "interpell" in (txt + " " + hlow):
            if abs_url.startswith(("http://", "https://")) and "madinterpello.portaleargo" not in hlow:
                signals["interpelli_url"] = abs_url

        if not signals["spaggiari_albo_url"] and ("/albo-online" in hlow or "/albo_online" in hlow):
            if is_spaggiari_site or "spaggiari" in hlow:
                signals["spaggiari_albo_url"] = abs_url

        is_albo_link = any(k in (txt + " " + hlow) for k in ("albo online", "albo pretorio", "albo-online", "albo-pretorio", "/servizio/albo"))
        is_other_link = any(k in (txt + " " + hlow) for k in ("interpell", "circolari"))
        if (is_albo_link or is_other_link) and abs_url.startswith(("http://", "https://")):
            if base_origin(abs_url) == base_origin(page_url) or any(
                d in hlow for d in ("albipretorionline", "portaleargo", "nuvola.madisoft", "spaggiari")
            ):
                if is_albo_link and abs_url not in albo_priority:
                    albo_priority.append(abs_url)
                elif is_other_link and abs_url not in other_subpages and abs_url not in albo_priority:
                    other_subpages.append(abs_url)

    signals["albo_subpages"] = (albo_priority + other_subpages)[:3]
    return signals


async def _probe_single_school(
    client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
    school: School,
) -> School:
    """Sonda il sito della scuola per individuare i connettori migliori."""
    raw_candidates = [u for u in [school.website_url, *school.extra_urls] if u]
    if not raw_candidates:
        school.last_discovered_at = utc_now_iso()
        return school

    candidates: list[str] = []
    for u in raw_candidates:
        if u not in candidates:
            candidates.append(u)
        for alt in domain_fallback_urls(u):
            if alt and alt not in candidates:
                candidates.append(alt)

    async with sem:
        resp = None
        for cand_url in candidates:
            r = await safe_get(client, cand_url, retries=1)
            if r is not None and r.status_code == 509:
                await asyncio.sleep(2.0)
                r = await safe_get(client, cand_url, retries=1)
            if r is not None and r.status_code < 400:
                resp = r
                school.website_url = cand_url
                break

        if resp is None or resp.status_code >= 400:
            school.extra_urls = []
            school.last_discovered_at = utc_now_iso()
            return school

        final_url = str(resp.url)
        school.website_url = final_url
        origin = base_origin(final_url)

        sig = _detect_signals_in_html(resp.text, final_url)
        argo_cod = str(sig["argo_cod_cli"])
        spaggiari_url = str(sig["spaggiari_albo_url"])
        nuvola_url = str(sig["nuvola_url"])
        is_wp = bool(sig["is_wp"])
        interpelli_url = str(sig["interpelli_url"])
        subpages: list[str] = list(sig["albo_subpages"])  # type: ignore[arg-type]

        # Se mancano connettori albo strutturati, ispeziona fino a 2 sottopagine (es. /albo-pretorio/, /albo-online/)
        if not argo_cod and not nuvola_url and subpages:
            for sub in subpages[:2]:
                if sub == final_url:
                    continue
                sub_resp = await safe_get(client, sub, retries=0)
                if not sub_resp or sub_resp.status_code >= 400:
                    continue
                sub_sig = _detect_signals_in_html(sub_resp.text, str(sub_resp.url))
                if not argo_cod and sub_sig["argo_cod_cli"]:
                    argo_cod = str(sub_sig["argo_cod_cli"])
                if not nuvola_url and sub_sig["nuvola_url"]:
                    nuvola_url = str(sub_sig["nuvola_url"])
                if not spaggiari_url and sub_sig["spaggiari_albo_url"]:
                    spaggiari_url = str(sub_sig["spaggiari_albo_url"])
                if not spaggiari_url and ("spaggiari" in sub_resp.text.lower() and "albo" in sub.lower()):
                    spaggiari_url = str(sub_resp.url)
                if not interpelli_url and sub_sig["interpelli_url"]:
                    interpelli_url = str(sub_sig["interpelli_url"])

        # Verifica RSS Argo reale
        connectors: list[str] = []
        if argo_cod:
            rss_url = f"https://generale.portaleargo.it/albopretorio/api/public/atti/rss/{argo_cod}"
            rss_resp = await safe_get(client, rss_url, retries=0)
            if rss_resp and rss_resp.status_code == 200 and "<rss" in rss_resp.text[:300].lower():
                school.argo_cod_cli = argo_cod
                connectors.append("argo_albo")
            else:
                school.argo_cod_cli = ""

        if spaggiari_url:
            school.spaggiari_albo_url = spaggiari_url
            connectors.append("spaggiari_albo")

        if nuvola_url:
            school.nuvola_url = nuvola_url
            connectors.append("nuvola_albo")

        # Verifica WP REST API
        if is_wp:
            wp_check = await safe_get(client, f"{origin}/wp-json/wp/v2/posts?per_page=1", retries=0)
            if wp_check and wp_check.status_code == 200 and wp_check.text.lstrip().startswith("["):
                school.wp_api_url = origin
                connectors.append("wordpress")

        school.interpelli_url = interpelli_url
        school.extra_urls = [u for u in [interpelli_url, *subpages] if u][:4]
        if not connectors:
            connectors.append("generic_html")

        school.connectors = connectors
        school.last_discovered_at = utc_now_iso()
        return school


async def discover_schools(config: AppConfig, db: Database) -> DiscoveryStats:
    """Esegue la discovery completa dal CSV MIM, sonda i siti scolastici e salva su SQLite."""
    t0 = time.monotonic()
    stats = DiscoveryStats()

    async with create_async_client(timeout_s=min(config.scraping.request_timeout_s, 12)) as client:
        csv_text = await _fetch_mim_csv(client, config)
        schools = parse_mim_csv(csv_text, config)
        logger.info("Trovati %d istituti rilevanti dal dataset MIM.", len(schools))

        sem = asyncio.Semaphore(min(config.scraping.concurrency, 8))
        probed = await asyncio.gather(
            *[_probe_single_school(client, sem, s) for s in schools],
            return_exceptions=False,
        )

    for s in probed:
        db.upsert_school(s)
        stats.total_by_zone[s.zone_key] = stats.total_by_zone.get(s.zone_key, 0) + 1
        if s.website_url:
            stats.with_website_by_zone[s.zone_key] = stats.with_website_by_zone.get(s.zone_key, 0) + 1
        if not s.connectors:
            stats.unreachable_count += 1
        for conn in s.connectors:
            stats.connectors_count[conn] = stats.connectors_count.get(conn, 0) + 1

    db.set_meta("last_discovery_at", utc_now_iso())
    stats.duration_s = round(time.monotonic() - t0, 2)
    return stats
