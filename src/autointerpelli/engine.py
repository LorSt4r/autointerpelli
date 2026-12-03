"""Motore di orchestrazione scansione, arricchimento, deduplica e persistenza."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from autointerpelli.collectors.argo_albo import collect_argo_albo, enrich_argo_notice
from autointerpelli.collectors.base import create_async_client, extract_pdf_links_and_apply, make_soup, safe_get
from autointerpelli.collectors.generic_html import collect_generic_html
from autointerpelli.collectors.nuvola_albo import collect_nuvola
from autointerpelli.collectors.spaggiari_albo import collect_spaggiari
from autointerpelli.collectors.ust_torino import collect_ust_torino_split
from autointerpelli.collectors.ust_trapani import collect_ust_trapani
from autointerpelli.collectors.wordpress_site import collect_wordpress
from autointerpelli.config import AppConfig
from autointerpelli.db import Database, utc_now_iso
from autointerpelli.discovery import discover_schools
from autointerpelli.matching import (
    classify_ust_zone,
    compute_dedup_key,
    extract_matching_classes,
    extract_metadata,
    is_interpello_candidate,
    is_notice_open,
    normalize_whitespace,
    parse_date_iso,
    parse_deadline_iso,
    strip_accents,
)
from autointerpelli.models import ConnectorRunStat, EnrichedNotice, RawNotice, ScanStats, School
from autointerpelli.pdf_reader import extract_pdf_bytes, fetch_and_extract_pdf_text, rank_pdf_urls, score_pdf_name

logger = logging.getLogger(__name__)


class ScanEngine:
    """Esegue un ciclo completo di discovery (se dovuta), raccolta, filtro e deduplica."""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db

    def _discovery_due(self, zone_keys: list[str]) -> bool:
        schools = self.db.get_schools(zone_keys)
        if not schools:
            return True
        last_disc = self.db.get_meta("last_discovery_at")
        if not last_disc:
            return True
        try:
            dt = datetime.fromisoformat(last_disc)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return datetime.now(UTC) - dt > timedelta(days=self.config.scraping.discovery_refresh_days)
        except ValueError:
            return True

    async def _scan_single_school(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        spaggiari_sem: asyncio.Semaphore,
        school: School,
    ) -> tuple[list[RawNotice], bool, str, dict[str, tuple[int, bool]]]:
        async with sem:
            collected: list[RawNotice] = []
            errors: list[str] = []
            any_ok = False
            per_connector: dict[str, tuple[int, bool]] = {}

            connectors = school.connectors or ["generic_html"]
            for conn in connectors:
                try:
                    batch: list[RawNotice] = []
                    if conn == "argo_albo":
                        batch = await collect_argo_albo(client, school)
                        any_ok = True
                    elif conn == "spaggiari_albo":
                        async with spaggiari_sem:
                            batch = await collect_spaggiari(client, school)
                            await asyncio.sleep(0.8)
                        any_ok = True
                    elif conn == "nuvola_albo":
                        batch = await collect_nuvola(client, school)
                        any_ok = True
                    elif conn == "wordpress":
                        batch = await collect_wordpress(client, school)
                        any_ok = True
                    elif conn == "generic_html":
                        batch = await collect_generic_html(client, school)
                        any_ok = True
                    collected.extend(batch)
                    per_connector[conn] = (len(batch), True)
                except Exception as exc:
                    errors.append(f"{conn}: {exc}")
                    per_connector[conn] = (0, False)

            return collected, any_ok, "; ".join(errors), per_connector

    async def _enrich_candidate(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        raw: RawNotice,
    ) -> bool:
        """Arricchisce un candidato con pagina dettaglio e/o PDF. Ritorna False se annullato."""
        max_pdf = self.config.scraping.pdf_max_bytes
        async with sem:
            if raw.source_type == "argo_albo":
                return await enrich_argo_notice(
                    client,
                    raw,
                    max_pdf_bytes=max_pdf,
                    db=self.db,
                    target_classes=self.config.target_classes,
                )

            # Se non abbiamo ancora testo dettagliato, scarica URL (PDF/.p7m diretto o pagina HTML)
            if not raw.detail_text:
                if raw.url.lower().endswith((".pdf", ".pdf.p7m")):
                    pdf_txt = await fetch_and_extract_pdf_text(
                        client,
                        raw.url,
                        max_bytes=max_pdf,
                        db=self.db,
                    )
                    if pdf_txt:
                        raw.detail_text = pdf_txt
                    return True

                resp = await safe_get(client, raw.url, retries=1)
                if resp and resp.status_code == 200:
                    ctype = resp.headers.get("content-type", "").lower()
                    if (
                        "pdf" in ctype
                        or resp.content.startswith(b"%PDF")
                        or b"%PDF-" in resp.content[:4096]
                    ):
                        pdf_txt, _ = await extract_pdf_bytes(resp.content, db=self.db)
                        if pdf_txt:
                            raw.detail_text = pdf_txt
                        return True
                    soup = make_soup(resp.text)
                    main = soup.find("main") or soup.find("article") or soup.body or soup
                    raw.detail_text = normalize_whitespace(main.get_text(" ", strip=True))[:6000]
                    pdfs, links = extract_pdf_links_and_apply(resp.text, str(resp.url))
                    for p in pdfs:
                        if p not in raw.pdf_urls:
                            raw.pdf_urls.append(p)
                    for l in links:
                        if l not in raw.page_links:
                            raw.page_links.append(l)

            # Se abbiamo PDF allegati, leggi fino a 3 PDF ordinati per priorità;
            # continua su eventuali altri bandi veri (score > 0) anche dopo il primo match
            for purl in rank_pdf_urls(raw.pdf_urls)[:3]:
                combined_so_far = f"{raw.title}\n{raw.snippet}\n{raw.detail_text}"
                has_cls = bool(extract_matching_classes(combined_so_far, self.config.target_classes))
                has_dead = bool(extract_metadata(combined_so_far, raw.page_links)["deadline"])
                if has_cls and has_dead and score_pdf_name(purl) <= 0:
                    break
                pdf_txt = await fetch_and_extract_pdf_text(client, purl, max_bytes=max_pdf, db=self.db)
                if pdf_txt:
                    raw.detail_text = f"{raw.detail_text}\n{pdf_txt}".strip()

            return True

    def _build_school_indexes(
        self, schools: list[School]
    ) -> tuple[dict[str, set[str]], dict[str, list[str]], dict[str, School]]:
        codes_by_zone: dict[str, set[str]] = {}
        names_by_zone: dict[str, list[str]] = {}
        by_code: dict[str, School] = {}

        for s in schools:
            by_code[s.code.upper()] = s
            codes_by_zone.setdefault(s.zone_key, set()).add(s.code.upper())
            clean_name = normalize_whitespace(strip_accents(s.name)).lower()
            names_by_zone.setdefault(s.zone_key, []).append(clean_name)

        return codes_by_zone, names_by_zone, by_code

    def _resolve_ust_school(
        self,
        raw: RawNotice,
        full_text: str,
        detected_comune: str,
        by_code: dict[str, School],
    ) -> tuple[str, str, str]:
        """Prova ad associare un post UST alla scuola reale (per migliorare deduplica e titolo)."""
        m_code = re.search(r"\b((?:TO|TP)[A-Z]{2}[A-Z0-9]{6})\b", full_text, re.I)
        if m_code:
            code = m_code.group(1).upper()
            if code in by_code:
                sc = by_code[code]
                return sc.code, sc.name, sc.comune
            return code, raw.school_name, detected_comune or raw.comune

        return raw.school_code, raw.school_name, detected_comune or raw.comune

    async def run_scan(self, *, limit_schools: int | None = None) -> tuple[list[EnrichedNotice], list[EnrichedNotice], ScanStats]:
        """
        Esegue una scansione completa.
        Ritorna `(to_notify, all_matched, stats)`.
        """
        t0 = time.monotonic()
        stats = ScanStats(started_at=utc_now_iso())
        active_zones = self.config.active_zone_keys()

        if self._discovery_due(active_zones):
            logger.info("Avvio discovery scuole dal dataset MIM...")
            await discover_schools(self.config, self.db)

        schools = self.db.get_schools(active_zones)
        if limit_schools is not None:
            schools = schools[:limit_schools]

        codes_by_zone, names_by_zone, by_code = self._build_school_indexes(
            self.db.get_schools(active_zones)
        )

        is_first_run = not self.db.is_seeded()
        stats.first_run = is_first_run

        sem = asyncio.Semaphore(self.config.scraping.concurrency)
        spaggiari_sem = asyncio.Semaphore(1)
        raw_items: list[RawNotice] = []
        connector_stats: dict[str, ConnectorRunStat] = {}

        def _get_cstat(conn_name: str) -> ConnectorRunStat:
            if conn_name not in connector_stats:
                connector_stats[conn_name] = ConnectorRunStat(connector=conn_name)
            return connector_stats[conn_name]

        async with create_async_client(timeout_s=self.config.scraping.request_timeout_s) as client:
            # 1. Raccogli dagli UST abilitati
            torino_zones = [
                zk for zk in active_zones
                if self.config.zones[zk].provincia.upper() == "TORINO"
            ]
            ust_tasks = []
            if torino_zones:
                ust_tasks.append(("torino_city", "ust_torino_split", collect_ust_torino_split(client)))
            if "trapani_prov" in active_zones:
                ust_tasks.append(("trapani_prov", "ust_trapani", collect_ust_trapani(client)))

            if ust_tasks:
                ust_results = await asyncio.gather(*(t[2] for t in ust_tasks), return_exceptions=True)
                for (zkey, conn_name, _), res in zip(ust_tasks, ust_results):
                    stats.ust_sources_scanned += 1
                    if conn_name == "ust_torino_split":
                        cstat_wp = _get_cstat("ust_torino_wp")
                        cstat_srv = _get_cstat("ust_torino_servizi")
                        cstat_wp.sources_attempted += 1
                        cstat_srv.sources_attempted += 1
                        if isinstance(res, Exception):
                            stats.ust_errors += 1
                            cstat_wp.error_count += 1
                            cstat_srv.error_count += 1
                            logger.warning("Errore collector UST %s: %s", zkey, res)
                        else:
                            wp_items, wp_ok, srv_items, srv_ok = res
                            if not wp_ok:
                                stats.ust_errors += 1
                                cstat_wp.error_count += 1
                            else:
                                cstat_wp.sources_ok += 1
                                cstat_wp.items_fetched += len(wp_items)
                                if not wp_items:
                                    cstat_wp.sources_empty += 1
                            if not srv_ok:
                                cstat_srv.error_count += 1
                            else:
                                cstat_srv.sources_ok += 1
                                cstat_srv.items_fetched += len(srv_items)
                                if not srv_items:
                                    cstat_srv.sources_empty += 1
                            raw_items.extend(wp_items)
                            raw_items.extend(srv_items)
                        continue

                    cstat = _get_cstat(conn_name)
                    cstat.sources_attempted += 1
                    if isinstance(res, Exception):
                        stats.ust_errors += 1
                        cstat.error_count += 1
                        logger.warning("Errore collector UST %s: %s", zkey, res)
                    else:
                        items, ok = res
                        if not ok:
                            stats.ust_errors += 1
                            cstat.error_count += 1
                        else:
                            cstat.sources_ok += 1
                            cstat.items_fetched += len(items)
                            if not items:
                                cstat.sources_empty += 1
                        raw_items.extend(items)

            # 2. Raccogli da tutte le scuole
            school_results = await asyncio.gather(
                *[self._scan_single_school(client, sem, spaggiari_sem, s) for s in schools],
                return_exceptions=True,
            )
            for school, res in zip(schools, school_results):
                stats.schools_scanned += 1
                if isinstance(res, Exception):
                    stats.schools_errors += 1
                    self.db.record_school_health(school.code, False, str(res))
                    for conn in (school.connectors or ["generic_html"]):
                        cstat = _get_cstat(conn)
                        cstat.sources_attempted += 1
                        cstat.error_count += 1
                else:
                    items, any_ok, err_msg, per_connector = res
                    if any_ok:
                        self.db.record_school_health(school.code, True, items_count=len(items))
                    else:
                        stats.schools_errors += 1
                        self.db.record_school_health(school.code, False, err_msg or "unreachable")
                    for conn, (cnt, ok) in per_connector.items():
                        cstat = _get_cstat(conn)
                        cstat.sources_attempted += 1
                        if ok:
                            cstat.sources_ok += 1
                            cstat.items_fetched += cnt
                            if cnt == 0:
                                cstat.sources_empty += 1
                        else:
                            cstat.error_count += 1
                    raw_items.extend(items)

            # 3. Filtra già visti e non candidati
            seen_in_run: set[str] = set()
            candidates: list[RawNotice] = []
            for item in raw_items:
                stats.raw_items_seen += 1
                if item.url in seen_in_run:
                    continue
                seen_in_run.add(item.url)
                if self.db.notice_exists_by_url(item.url):
                    continue
                if not is_interpello_candidate(item.title, f"{item.snippet} {item.detail_text}"):
                    continue
                candidates.append(item)

            stats.candidates_checked = len(candidates)

            # 4. Arricchimento concorrente dei candidati nuovi
            enrich_results = await asyncio.gather(
                *[self._enrich_candidate(client, sem, c) for c in candidates],
                return_exceptions=True,
            )

        # 5. Classificazione finale, filtro zona, deduplica & salvataggio DB
        all_matched: list[EnrichedNotice] = []
        to_notify: list[EnrichedNotice] = []

        for raw, enr_res in zip(candidates, enrich_results):
            if isinstance(enr_res, Exception) or enr_res is False:
                continue

            full_text = "\n".join(p for p in [raw.title, raw.snippet, raw.detail_text, raw.deadline_hint] if p)

            # Validazione geografica per gli UST
            detected_comune = raw.comune
            if raw.source_type == "ust_torino":
                accepted = False
                for zkey in torino_zones:
                    ok_z, det_com = classify_ust_zone(
                        zkey,
                        full_text,
                        known_school_codes=codes_by_zone.get(zkey, set()),
                        known_school_names=names_by_zone.get(zkey, []),
                    )
                    if ok_z:
                        accepted = True
                        raw.zone_key = zkey
                        detected_comune = det_com or raw.comune
                        break
                if not accepted:
                    continue
            elif raw.source_type == "ust_trapani":
                accepted, det_com = classify_ust_zone(
                    raw.zone_key,
                    full_text,
                    known_school_codes=codes_by_zone.get(raw.zone_key, set()),
                    known_school_names=names_by_zone.get(raw.zone_key, []),
                )
                if not accepted:
                    continue
                detected_comune = det_com or raw.comune

            matched_classes = extract_matching_classes(full_text, self.config.target_classes)

            if not matched_classes:
                # Salva come non rilevante così non viene riscaricato al giro successivo
                irrelevant = EnrichedNotice(
                    source_type=raw.source_type,
                    source_id=raw.source_id,
                    school_code=raw.school_code,
                    school_name=raw.school_name,
                    comune=detected_comune,
                    provincia=raw.provincia,
                    zone_key=raw.zone_key,
                    title=raw.title,
                    url=raw.url,
                    dedup_key="",
                    published_at=raw.published_at,
                    matched_classes=[],
                    snippet=raw.snippet[:300],
                )
                self.db.insert_notice(irrelevant, mark_notified=True)
                continue

            school_code, school_name, final_comune = (
                self._resolve_ust_school(raw, full_text, detected_comune, by_code)
                if raw.source_type in ("ust_torino", "ust_trapani")
                else (raw.school_code, raw.school_name, raw.comune)
            )

            meta = extract_metadata(full_text, raw.page_links)
            deadline = meta["deadline"] or raw.deadline_hint
            published_date = parse_date_iso(raw.published_at) or parse_date_iso(raw.title)
            deadline_dt = parse_deadline_iso(deadline, raw.published_at or published_date)
            dedup_key = compute_dedup_key(school_code, school_name, matched_classes, raw.title)
            is_dup = self.db.has_recent_dedup_key(dedup_key, hours=72)
            now_rome = datetime.now(ZoneInfo("Europe/Rome"))
            is_expired = bool(deadline_dt) and not is_notice_open(published_date, deadline_dt, now_rome)

            enriched = EnrichedNotice(
                source_type=raw.source_type,
                source_id=raw.source_id,
                school_code=school_code,
                school_name=school_name,
                comune=final_comune,
                provincia=raw.provincia,
                zone_key=raw.zone_key,
                title=raw.title,
                url=raw.url,
                dedup_key=dedup_key,
                published_at=raw.published_at,
                published_date=published_date,
                deadline=deadline,
                deadline_dt=deadline_dt,
                hours_info=meta["hours_info"],
                apply_url=meta["apply_url"],
                matched_classes=matched_classes,
                snippet=raw.snippet[:300],
            )

            inserted_id = self.db.insert_notice(
                enriched,
                mark_notified=(is_first_run or is_dup or is_expired),
            )
            if inserted_id is None:
                continue

            stats.matched_total += 1
            all_matched.append(enriched)
            if is_dup:
                stats.deduplicated += 1
            else:
                stats.new_stored += 1
                if not is_first_run and not is_expired:
                    to_notify.append(enriched)

        if is_first_run:
            self.db.mark_seeded()

        stats.finished_at = utc_now_iso()
        stats.duration_s = round(time.monotonic() - t0, 2)
        stats.connector_stats = connector_stats
        if limit_schools is None:
            for cstat in connector_stats.values():
                self.db.record_connector_run(cstat, run_at=stats.started_at)
            stats.drift_alerts = self.db.detect_connector_drift(connector_stats)
        self.db.set_meta("last_scan_at", stats.finished_at)
        self.db.set_meta("last_scan_duration_s", str(stats.duration_s))

        return to_notify, all_matched, stats
