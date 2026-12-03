"""Collector per Albo Pretorio Argo tramite RSS pubblico + API JSON / allegati S3."""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING

import httpx

from autointerpelli.collectors.base import safe_get
from autointerpelli.matching import extract_matching_classes, extract_metadata
from autointerpelli.models import RawNotice, School
from autointerpelli.pdf_reader import extract_pdf_bytes, fetch_and_extract_pdf_text, score_pdf_name

if TYPE_CHECKING:
    from autointerpelli.db import Database

logger = logging.getLogger(__name__)

_ARGO_RSS_TMPL = "https://generale.portaleargo.it/albopretorio/api/public/atti/rss/{cod_cli}"
_ARGO_ATTO_TMPL = "https://generale.portaleargo.it/albopretorio/api/public/atti/online/{atto_id}"
_ARGO_ALLEGATO_TMPL = "https://generale.portaleargo.it/albopretorio/api/public/atti/allegati/{uuid}"
_ATTO_ID_RE = re.compile(r"[?&]id=(\d+)")


def parse_argo_rss(xml_text: str, school: School) -> list[RawNotice]:
    """Analizza il feed RSS 2.0 dell'Albo Pretorio Argo."""
    items: list[RawNotice] = []
    if not xml_text or "<rss" not in xml_text[:400].lower():
        return items

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.debug("XML RSS Argo malformato per %s: %s", school.code, exc)
        return items

    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        desc = (item.findtext("description") or "").strip()
        if not title or not link:
            continue
        m_id = _ATTO_ID_RE.search(link)
        atto_id = m_id.group(1) if m_id else link
        items.append(
            RawNotice(
                source_type="argo_albo",
                source_id=atto_id,
                title=title,
                url=link,
                school_code=school.code,
                school_name=school.name,
                comune=school.comune,
                provincia=school.provincia,
                zone_key=school.zone_key,
                published_at=pub_date,
                snippet=desc[:300] or title,
            )
        )
    return items


async def collect_argo_albo(client: httpx.AsyncClient, school: School) -> list[RawNotice]:
    """Scarica gli atti correnti dal feed RSS Argo della scuola."""
    if not school.argo_cod_cli:
        return []
    url = _ARGO_RSS_TMPL.format(cod_cli=school.argo_cod_cli)
    resp = await safe_get(client, url, retries=1)
    if not resp or resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code if resp else 'ERR'} su Argo RSS {school.argo_cod_cli}")
    return parse_argo_rss(resp.text, school)


async def enrich_argo_notice(
    client: httpx.AsyncClient,
    notice: RawNotice,
    *,
    max_pdf_bytes: int = 5_242_880,
    db: Database | None = None,
    target_classes: list[str] | None = None,
    max_pdfs: int = 3,
) -> bool:
    """
    Arricchisce un avviso Argo con i dettagli dell'atto (/online/{id}) e fino a `max_pdfs` allegati PDF/.pdf.p7m.
    Ritorna False se l'atto risulta annullato.
    """
    if not notice.source_id.isdigit():
        return True

    detail_url = _ARGO_ATTO_TMPL.format(atto_id=notice.source_id)
    resp = await safe_get(client, detail_url, retries=1)
    if not resp or resp.status_code != 200:
        return True

    try:
        data = resp.json()
    except Exception:
        return True

    if data.get("annullato"):
        return False

    parts: list[str] = []
    if data.get("descrizione"):
        parts.append(str(data["descrizione"]))
    if data.get("categoriaDenominazione"):
        parts.append(str(data["categoriaDenominazione"]))
    if data.get("dataArchiviazioneEffettiva"):
        notice.deadline_hint = f"fino al {data['dataArchiviazioneEffettiva']}"

    allegati = data.get("allegati") or []
    pdf_candidates: list[tuple[str, str]] = []
    for att in allegati:
        nome = str(att.get("nome") or "")
        if nome:
            parts.append(nome)
        if nome.lower().endswith((".pdf", ".pdf.p7m")) and att.get("uuid"):
            pdf_candidates.append((nome, str(att["uuid"])))

    pdf_candidates.sort(key=lambda item: score_pdf_name(item[0]), reverse=True)
    selected = pdf_candidates[:max_pdfs]

    for idx, (_, uid) in enumerate(selected):
        presign_resp = await safe_get(
            client,
            _ARGO_ALLEGATO_TMPL.format(uuid=uid),
            retries=1,
        )
        if not presign_resp or presign_resp.status_code != 200:
            continue

        content_type = presign_resp.headers.get("content-type", "").lower()
        if (
            "pdf" in content_type
            or presign_resp.content.startswith(b"%PDF")
            or b"%PDF-" in presign_resp.content[:4096]
        ):
            pdf_txt, _ = await extract_pdf_bytes(presign_resp.content, db=db)
            if pdf_txt:
                parts.append(pdf_txt)
        else:
            # Formato standard Argo: stringa JSON con URL S3 firmato
            try:
                s3_url = presign_resp.json()
                if isinstance(s3_url, str) and s3_url.startswith("http"):
                    pdf_txt = await fetch_and_extract_pdf_text(
                        client,
                        s3_url,
                        max_bytes=max_pdf_bytes,
                        db=db,
                    )
                    if pdf_txt:
                        parts.append(pdf_txt)
            except Exception:
                pass

        if target_classes:
            combined = "\n".join([notice.title, notice.snippet, *parts])
            has_cls = bool(extract_matching_classes(combined, target_classes))
            has_dead = bool(notice.deadline_hint or extract_metadata(combined, notice.page_links)["deadline"])
            if has_cls and has_dead:
                if idx + 1 >= len(selected) or score_pdf_name(selected[idx + 1][0]) <= 0:
                    break

    notice.detail_text = "\n".join(parts)
    return True
