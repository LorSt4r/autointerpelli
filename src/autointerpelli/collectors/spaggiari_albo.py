"""Collector per Albo Pretorio Spaggiari (/albo-online)."""

from __future__ import annotations

import hashlib
import logging
import re
from urllib.parse import urljoin

import httpx

from autointerpelli.collectors.base import extract_links_with_context, make_soup, safe_get
from autointerpelli.models import RawNotice, School

logger = logging.getLogger(__name__)

_DATE_RE = re.compile(r"\b(\d{2}/\d{2}/\d{4})\b")


def parse_spaggiari_html(html: str, albo_url: str, school: School) -> list[RawNotice]:
    """Estrae gli atti pubblicati dalla pagina HTML dell'Albo Spaggiari."""
    soup = make_soup(html)
    items: list[RawNotice] = []
    seen_urls: set[str] = set()

    # Layout 1: card Bootstrap Spaggiari (<div class="media-body"> con <h3 class="media-heading">)
    for card in soup.select("div.media-body"):
        heading = card.select_one("h3.media-heading")
        if not heading:
            continue
        title = " ".join(heading.get_text(" ", strip=True).split())
        if not title:
            continue

        card_text = " ".join(card.get_text(" ", strip=True).split())
        m_date = _DATE_RE.search(card_text)
        pub_date = m_date.group(1) if m_date else ""

        file_names = [
            " ".join(el.get_text(" ", strip=True).split())
            for el in card.select(".box-allegato-titolo")
            if el.get_text(strip=True)
        ]

        attachment_urls: list[str] = []
        seen_base_att: set[str] = set()
        for a in card.select("a[href]"):
            href = (a.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            abs_u = urljoin(albo_url, href).split("#")[0]
            hlow = abs_u.lower()
            if any(skip in hlow for skip in ("categoria=", "loginsp", "spid", "cookie", "privacy")):
                continue
            title_attr = str(a.get("title") or "").lower()
            if "sdg2/documenti/" in hlow or ".pdf" in hlow or "allegato" in title_attr:
                base_u = abs_u.split("?")[0]
                if base_u not in seen_base_att:
                    seen_base_att.add(base_u)
                    attachment_urls.append(base_u)

        if attachment_urls:
            notice_url = attachment_urls[0]
        else:
            slug = hashlib.sha1(f"{title}|{pub_date}".encode("utf-8")).hexdigest()[:10]
            notice_url = f"{albo_url.split('#')[0]}#atto-{slug}"

        if notice_url in seen_urls:
            continue
        seen_urls.add(notice_url)

        snippet_parts = [card_text[:240]]
        if file_names:
            snippet_parts.append(" ".join(file_names))
        snippet = " | ".join(snippet_parts)[:300]

        items.append(
            RawNotice(
                source_type="spaggiari_albo",
                source_id=notice_url,
                title=title,
                url=notice_url,
                school_code=school.code,
                school_name=school.name,
                comune=school.comune,
                provincia=school.provincia,
                zone_key=school.zone_key,
                published_at=pub_date,
                snippet=snippet,
                pdf_urls=attachment_urls,
            )
        )

    # Layout 2: tabelle <tr> (solo se nessuna card Bootstrap trovata)
    if not items:
        for tr in soup.find_all("tr"):
            row_text = " ".join(tr.get_text(" ", strip=True).split())
            if len(row_text) < 12:
                continue
            links = tr.find_all("a", href=True)
            if not links:
                continue
            chosen = None
            pdf_urls: list[str] = []
            for a in links:
                href = (a.get("href") or "").strip()
                if not href or href.startswith(("#", "javascript:")):
                    continue
                if "categoria=" in href or "order=" in href or "page=" in href:
                    continue
                abs_u = urljoin(albo_url, href)
                if ".pdf" in abs_u.lower() or "download" in abs_u.lower():
                    pdf_urls.append(abs_u)
                if chosen is None:
                    chosen = (abs_u, " ".join(a.get_text(" ", strip=True).split()))
            if not chosen:
                continue
            url, link_txt = chosen
            if url in seen_urls:
                continue
            seen_urls.add(url)

            title = link_txt if len(link_txt) >= 15 else row_text[:220]
            m_date = _DATE_RE.search(row_text)
            pub_date = m_date.group(1) if m_date else ""

            items.append(
                RawNotice(
                    source_type="spaggiari_albo",
                    source_id=url,
                    title=title,
                    url=url,
                    school_code=school.code,
                    school_name=school.name,
                    comune=school.comune,
                    provincia=school.provincia,
                    zone_key=school.zone_key,
                    published_at=pub_date,
                    snippet=row_text[:300],
                    pdf_urls=pdf_urls,
                )
            )

    # Fallback se la pagina non usa <table> ma link/card
    if not items:
        for abs_url, link_txt, ctx in extract_links_with_context(html, albo_url):
            if any(skip in abs_url.lower() for skip in ("categoria=", "loginsp", "spid", "cookie", "privacy")):
                continue
            if len(link_txt) < 12 and len(ctx) < 20:
                continue
            if abs_url in seen_urls:
                continue
            seen_urls.add(abs_url)
            pdf_urls = [abs_url] if ".pdf" in abs_url.lower() else []
            m_date = _DATE_RE.search(ctx)
            items.append(
                RawNotice(
                    source_type="spaggiari_albo",
                    source_id=abs_url,
                    title=link_txt if len(link_txt) >= 12 else ctx[:200],
                    url=abs_url,
                    school_code=school.code,
                    school_name=school.name,
                    comune=school.comune,
                    provincia=school.provincia,
                    zone_key=school.zone_key,
                    published_at=m_date.group(1) if m_date else "",
                    snippet=ctx[:300],
                    pdf_urls=pdf_urls,
                )
            )

    return items


async def collect_spaggiari(client: httpx.AsyncClient, school: School) -> list[RawNotice]:
    """Scarica e analizza l'Albo Online Spaggiari della scuola."""
    if not school.spaggiari_albo_url:
        return []
    resp = await safe_get(client, school.spaggiari_albo_url, retries=1)
    if not resp or resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code if resp else 'ERR'} su Spaggiari {school.spaggiari_albo_url}")
    return parse_spaggiari_html(resp.text, str(resp.url), school)
