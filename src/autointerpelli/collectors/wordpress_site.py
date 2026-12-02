"""Collector per siti scolastici WordPress (REST API wp-json + eventuale pagina /interpelli)."""

from __future__ import annotations

import html as html_lib
import logging
import re

import httpx

from autointerpelli.collectors.base import (
    extract_links_with_context,
    extract_pdf_links_and_apply,
    make_soup,
    safe_get,
)
from autointerpelli.models import RawNotice, School

logger = logging.getLogger(__name__)


def parse_wp_posts_json(posts: list[dict], school: School) -> list[RawNotice]:
    """Converte la risposta JSON di /wp-json/wp/v2/posts in RawNotice."""
    items: list[RawNotice] = []
    for post in posts:
        if not isinstance(post, dict):
            continue
        link = str(post.get("link") or "").strip()
        raw_title = str((post.get("title") or {}).get("rendered") or "").strip()
        title = " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", raw_title)).split())
        if not link or not title:
            continue

        content_html = str((post.get("content") or {}).get("rendered") or "")
        excerpt_html = str((post.get("excerpt") or {}).get("rendered") or "")
        soup = make_soup(content_html or excerpt_html)
        content_txt = " ".join(soup.get_text(" ", strip=True).split())
        pdf_urls, page_links = extract_pdf_links_and_apply(content_html, link)

        items.append(
            RawNotice(
                source_type="wordpress",
                source_id=str(post.get("id") or link),
                title=title,
                url=link,
                school_code=school.code,
                school_name=school.name,
                comune=school.comune,
                provincia=school.provincia,
                zone_key=school.zone_key,
                published_at=str(post.get("date") or "")[:10],
                snippet=content_txt[:300] or title,
                detail_text=content_txt,
                pdf_urls=pdf_urls,
                page_links=page_links,
            )
        )
    return items


async def collect_wordpress(client: httpx.AsyncClient, school: School) -> list[RawNotice]:
    """Interroga WP REST API (ricerca interpelli + ultimi articoli) e la pagina /interpelli/ se presente."""
    items: list[RawNotice] = []
    seen_urls: set[str] = set()
    any_ok = False

    if school.wp_api_url:
        endpoints = [
            f"{school.wp_api_url}/wp-json/wp/v2/posts?search=interpell&per_page=10",
            f"{school.wp_api_url}/wp-json/wp/v2/posts?per_page=12",
        ]
        for ep in endpoints:
            resp = await safe_get(client, ep, retries=1)
            if resp and resp.status_code == 200:
                try:
                    data = resp.json()
                    if isinstance(data, list):
                        any_ok = True
                        for item in parse_wp_posts_json(data, school):
                            if item.url not in seen_urls:
                                seen_urls.add(item.url)
                                items.append(item)
                except Exception:
                    pass

    # Molte scuole pubblicano l'elenco su una pagina statica /interpelli/ con link diretti a PDF/moduli
    if school.interpelli_url:
        resp_page = await safe_get(client, school.interpelli_url, retries=1)
        if resp_page and resp_page.status_code == 200:
            any_ok = True
            for abs_url, link_txt, ctx in extract_links_with_context(resp_page.text, str(resp_page.url)):
                if abs_url in seen_urls:
                    continue
                if any(skip in abs_url.lower() for skip in ("wp-login", "cookie", "privacy", "facebook.com", "youtube.com")):
                    continue
                if abs_url.lower().endswith((".odt", ".doc", ".docx", ".zip", ".rar")):
                    continue
                if len(link_txt) < 10 and ".pdf" not in abs_url.lower():
                    continue
                seen_urls.add(abs_url)
                pdf_urls = [abs_url] if ".pdf" in abs_url.lower() else []
                items.append(
                    RawNotice(
                        source_type="wordpress",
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

    if not any_ok and (school.wp_api_url or school.interpelli_url):
        raise RuntimeError(f"WordPress non raggiungibile per {school.code}")

    return items
