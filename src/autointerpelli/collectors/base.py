"""Utility HTTP resilienti e parsing HTML condiviso tra discovery e collector."""

from __future__ import annotations

import asyncio
import logging
import re
import ssl
from urllib.parse import urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7",
}


def create_async_client(timeout_s: int = 15) -> httpx.AsyncClient:
    """Crea un AsyncClient httpx con header browser e timeout configurabile."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_s, connect=min(timeout_s, 10)),
        headers=BROWSER_HEADERS,
        follow_redirects=True,
        limits=httpx.Limits(max_connections=40, max_keepalive_connections=15),
    )


def sanitize_school_url(raw: str) -> str:
    """Normalizza URL sporchi provenienti dal dataset MIM (es. 'https//...', senza schema)."""
    val = (raw or "").strip()
    if not val or val.lower().startswith(("non ", "n/d", "nd", "nessun", "-")):
        return ""

    # Corregge refusi frequenti senza ':'
    val = re.sub(r"^(https?)//+", r"\1://", val, flags=re.I)
    if not re.match(r"^https?://", val, flags=re.I):
        val = f"https://{val.lstrip('/')}"

    parsed = urlparse(val)
    if not parsed.netloc:
        return ""
    return urlunparse(parsed._replace(fragment=""))


def edu_fallback_url(url: str) -> str | None:
    """Se l'URL usa il vecchio dominio .gov.it, restituisce l'equivalente .edu.it."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.endswith(".gov.it"):
        new_host = host[:-7] + ".edu.it"
        return urlunparse(parsed._replace(netloc=new_host))
    return None


def domain_fallback_urls(url: str) -> list[str]:
    """Restituisce possibili domini alternativi (.edu.it / .it) per vecchi URL scolastici."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    out: list[str] = []
    if host.endswith(".gov.it"):
        base = host[:-7]
        out.append(urlunparse(parsed._replace(netloc=base + ".edu.it")))
        out.append(urlunparse(parsed._replace(netloc=base + ".it")))
    elif host.endswith(".it") and not host.endswith(".edu.it"):
        base = host[:-3]
        out.append(urlunparse(parsed._replace(netloc=base + ".edu.it")))
    return out


def base_origin(url: str) -> str:
    """Restituisce schema + host (es. https://www.scuola.edu.it)."""
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


async def safe_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    retries: int = 1,
    allow_insecure_tls: bool = True,
    headers: dict[str, str] | None = None,
) -> httpx.Response | None:
    """GET asincrona con retry su timeout/5xx/rate-limit (429/509) e fallback TLS per certificati rotti."""
    max_attempts = max(retries + 1, 3)
    for attempt in range(max_attempts):
        try:
            resp = await client.get(url, headers=headers)
            if resp.status_code in (429, 509) and attempt < max_attempts - 1:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code >= 500 and attempt < retries:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            return resp
        except httpx.ConnectError as exc:
            err_str = str(exc)
            is_ssl = isinstance(exc.__cause__, ssl.SSLError) or "SSL" in err_str or "CERTIFICATE" in err_str
            if is_ssl and allow_insecure_tls:
                try:
                    async with httpx.AsyncClient(
                        verify=False,
                        timeout=client.timeout,
                        headers=client.headers,
                        follow_redirects=True,
                    ) as insecure:
                        return await insecure.get(url, headers=headers)
                except Exception as exc2:
                    logger.debug("Fallback TLS fallito su %s: %s", url, exc2)
                    return None
            if attempt < retries:
                await asyncio.sleep(0.4)
                continue
            logger.debug("ConnectError su %s: %s", url, exc)
            return None
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            if attempt < retries:
                await asyncio.sleep(0.4 * (attempt + 1))
                continue
            logger.debug("Errore HTTP su %s: %s", url, exc)
            return None
        except Exception as exc:
            logger.debug("Errore inatteso su %s: %s", url, exc)
            return None
    return None


def make_soup(html: str) -> BeautifulSoup:
    """Crea BeautifulSoup usando lxml con fallback a html.parser."""
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def extract_links_with_context(html: str, base_url: str) -> list[tuple[str, str, str]]:
    """Estrae (url_assoluto, testo_link, testo_contenitore) da una pagina HTML."""
    soup = make_soup(html)
    seen: set[str] = set()
    results: list[tuple[str, str, str]] = []

    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        abs_url = urljoin(base_url, href).split("#")[0]
        if not abs_url.startswith(("http://", "https://")):
            continue
        link_text = " ".join(a.get_text(" ", strip=True).split())
        if not link_text and a.get("title"):
            link_text = " ".join(str(a["title"]).split())
        if not link_text:
            continue

        parent = a.find_parent(["tr", "li", "article", "div"])
        ctx_text = " ".join(parent.get_text(" ", strip=True).split())[:350] if parent else link_text
        key = f"{abs_url}|{link_text.lower()}"
        if key in seen:
            continue
        seen.add(key)
        results.append((abs_url, link_text, ctx_text))

    return results


def extract_pdf_links_and_apply(html: str, base_url: str) -> tuple[list[str], list[str]]:
    """Estrae link a PDF e link generali da una pagina di dettaglio avviso."""
    soup = make_soup(html)
    pdf_urls: list[str] = []
    all_links: list[str] = []
    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:")):
            continue
        abs_url = urljoin(base_url, href)
        if abs_url not in all_links:
            all_links.append(abs_url)
        low = abs_url.lower()
        link_txt = a.get_text(" ", strip=True).lower()
        if ".pdf" in low or ("allegat" in low and "download" in low) or link_txt.endswith(".pdf"):
            if abs_url not in pdf_urls:
                pdf_urls.append(abs_url)
    return pdf_urls, all_links
