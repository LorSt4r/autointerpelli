"""Collector fallback per siti scolastici generici (pagina /interpelli/, albo o homepage)."""

from __future__ import annotations

import logging

import httpx

from autointerpelli.collectors.base import extract_links_with_context, safe_get
from autointerpelli.models import RawNotice, School

logger = logging.getLogger(__name__)


async def collect_generic_html(client: httpx.AsyncClient, school: School) -> list[RawNotice]:
    """Scansiona pagina interpelli / extra_urls / homepage di una scuola senza connettore dedicato."""
    urls_to_check: list[str] = []
    for u in [school.interpelli_url, *school.extra_urls, school.website_url]:
        if u and u not in urls_to_check:
            urls_to_check.append(u)

    if not urls_to_check:
        return []

    items: list[RawNotice] = []
    seen_urls: set[str] = set()
    any_ok = False

    for target_url in urls_to_check[:3]:
        resp = await safe_get(client, target_url, retries=1)
        if not resp or resp.status_code >= 400:
            continue
        any_ok = True
        for abs_url, link_txt, ctx in extract_links_with_context(resp.text, str(resp.url)):
            if abs_url in seen_urls:
                continue
            low = abs_url.lower()
            if any(skip in low for skip in ("cookie", "privacy", "login", "spid", "facebook.com", "instagram.com", "twitter.com")):
                continue
            if low.endswith((".odt", ".doc", ".docx", ".zip", ".rar")):
                continue
            if len(link_txt) < 10 and ".pdf" not in low:
                continue
            seen_urls.add(abs_url)
            pdf_urls = [abs_url] if ".pdf" in low else []
            items.append(
                RawNotice(
                    source_type="generic_html",
                    source_id=abs_url,
                    title=link_txt if len(link_txt) >= 10 else ctx[:200],
                    url=abs_url,
                    school_code=school.code,
                    school_name=school.name,
                    comune=school.comune,
                    provincia=school.provincia,
                    zone_key=school.zone_key,
                    snippet=ctx[:300],
                    pdf_urls=pdf_urls,
                )
            )

    if not any_ok:
        raise RuntimeError(f"Sito non raggiungibile per {school.code}")
    return items
