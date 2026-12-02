"""Collector per bacheca digitale pubblica Nuvola Madisoft."""

from __future__ import annotations

import logging
import re
from urllib.parse import urljoin

import httpx

from autointerpelli.collectors.base import extract_links_with_context, make_soup, safe_get
from autointerpelli.models import RawNotice, School

logger = logging.getLogger(__name__)

_DATE_RE = re.compile(r"\b(\d{2}/\d{2}/\d{4})\b")


def parse_nuvola_html(html: str, nuvola_url: str, school: School) -> list[RawNotice]:
    """Estrae gli atti dalla bacheca digitale pubblica Nuvola Madisoft."""
    soup = make_soup(html)
    items: list[RawNotice] = []
    seen: set[str] = set()

    for tr in soup.find_all("tr"):
        row_text = " ".join(tr.get_text(" ", strip=True).split())
        if len(row_text) < 12:
            continue
        links = tr.find_all("a", href=True)
        if not links:
            continue
        first_url = urljoin(nuvola_url, links[0]["href"])
        if first_url in seen:
            continue
        seen.add(first_url)

        pdf_urls = [
            urljoin(nuvola_url, a["href"])
            for a in links
            if ".pdf" in (a.get("href") or "").lower() or "download" in (a.get("href") or "").lower()
        ]
        m_date = _DATE_RE.search(row_text)
        title = " ".join(links[0].get_text(" ", strip=True).split())
        if len(title) < 12:
            title = row_text[:220]
        items.append(
            RawNotice(
                source_type="nuvola_albo",
                source_id=first_url,
                title=title,
                url=first_url,
                school_code=school.code,
                school_name=school.name,
                comune=school.comune,
                provincia=school.provincia,
                zone_key=school.zone_key,
                published_at=m_date.group(1) if m_date else "",
                snippet=row_text[:300],
                pdf_urls=pdf_urls,
            )
        )

    if not items:
        for abs_url, link_txt, ctx in extract_links_with_context(html, nuvola_url):
            if abs_url in seen:
                continue
            if any(x in abs_url.lower() for x in ("login", "privacy", "cookie")):
                continue
            seen.add(abs_url)
            pdf_urls = [abs_url] if (".pdf" in abs_url.lower() or "download" in abs_url.lower()) else []
            m_date = _DATE_RE.search(ctx)
            items.append(
                RawNotice(
                    source_type="nuvola_albo",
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


async def collect_nuvola(client: httpx.AsyncClient, school: School) -> list[RawNotice]:
    """Scarica e analizza la bacheca pubblica Nuvola Madisoft."""
    if not school.nuvola_url:
        return []
    resp = await safe_get(client, school.nuvola_url, retries=1)
    if not resp or resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code if resp else 'ERR'} su Nuvola {school.nuvola_url}")
    return parse_nuvola_html(resp.text, str(resp.url), school)
