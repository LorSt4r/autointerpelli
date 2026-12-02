"""Collector per UST Trapani (tp.usr.sicilia.it via WordPress REST API)."""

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
from autointerpelli.models import RawNotice

logger = logging.getLogger(__name__)

UST_TRAPANI_POSTS_URL = "https://tp.usr.sicilia.it/wp-json/wp/v2/posts?search=interpell&per_page=20"
UST_TRAPANI_PAGE_URL = "https://tp.usr.sicilia.it/wp-json/wp/v2/pages/5225"


def parse_ust_trapani_posts(posts: list[dict]) -> list[RawNotice]:
    """Converte i post WP-JSON di UST Trapani in RawNotice."""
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
        soup = make_soup(content_html)
        content_txt = " ".join(soup.get_text(" ", strip=True).split())
        pdf_urls, page_links = extract_pdf_links_and_apply(content_html, link)

        items.append(
            RawNotice(
                source_type="ust_trapani",
                source_id=str(post.get("id") or link),
                title=title,
                url=link,
                school_name="UST Trapani",
                provincia="TRAPANI",
                zone_key="trapani_prov",
                published_at=str(post.get("date") or "")[:10],
                snippet=content_txt[:300] or title,
                detail_text=content_txt,
                pdf_urls=pdf_urls,
                page_links=page_links,
            )
        )
    return items


def parse_ust_trapani_page_json(page_data: dict) -> list[RawNotice]:
    """Estrae i link dalla pagina dedicata /personale-scuola/interpelli/ (ID 5225)."""
    content_html = str((page_data.get("content") or {}).get("rendered") or "")
    base_link = str(page_data.get("link") or "https://tp.usr.sicilia.it/personale-scuola/interpelli/")
    items: list[RawNotice] = []
    seen: set[str] = set()

    for abs_url, link_txt, ctx in extract_links_with_context(content_html, base_link):
        if "lcp_page" in abs_url or abs_url in seen:
            continue
        if len(link_txt) < 10:
            continue
        seen.add(abs_url)
        pdf_urls = [abs_url] if ".pdf" in abs_url.lower() else []
        items.append(
            RawNotice(
                source_type="ust_trapani",
                source_id=abs_url,
                title=link_txt,
                url=abs_url,
                school_name="UST Trapani",
                provincia="TRAPANI",
                zone_key="trapani_prov",
                snippet=ctx[:300],
                pdf_urls=pdf_urls,
            )
        )
    return items


async def collect_ust_trapani(client: httpx.AsyncClient) -> tuple[list[RawNotice], bool]:
    """Raccoglie gli interpelli pubblicati dall'UST Trapani (WP-JSON posts + pagina 5225)."""
    items: list[RawNotice] = []
    seen_urls: set[str] = set()
    ok = False

    resp_posts = await safe_get(client, UST_TRAPANI_POSTS_URL, retries=1)
    if resp_posts and resp_posts.status_code == 200:
        try:
            data = resp_posts.json()
            if isinstance(data, list):
                ok = True
                for item in parse_ust_trapani_posts(data):
                    if item.url not in seen_urls:
                        seen_urls.add(item.url)
                        items.append(item)
        except Exception:
            pass

    resp_page = await safe_get(client, UST_TRAPANI_PAGE_URL, retries=1)
    if resp_page and resp_page.status_code == 200:
        try:
            page_data = resp_page.json()
            if isinstance(page_data, dict):
                ok = True
                for item in parse_ust_trapani_page_json(page_data):
                    if item.url not in seen_urls:
                        seen_urls.add(item.url)
                        items.append(item)
        except Exception:
            pass

    if not ok:
        logger.warning("UST Trapani non raggiungibile.")

    return items, ok
