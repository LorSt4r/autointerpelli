"""Collector per UST Torino (istruzionepiemonte.it + portale servizi interpello2026 best-effort)."""

from __future__ import annotations

import hashlib
import logging
import re
from urllib.parse import urljoin

import httpx

from autointerpelli.collectors.base import make_soup, safe_get
from autointerpelli.models import RawNotice

logger = logging.getLogger(__name__)

UST_TORINO_HTML_URL = "https://www.istruzionepiemonte.it/torino/interpelli-supplenze/"
UST_TORINO_SERVIZI_URL = "https://servizi.istruzionepiemonte.it/interpello2026/ric_interpello_ambito_to.php"

_POST_URL_RE = re.compile(r"/torino/\d{4}/\d{2}/\d{2}/", re.I)


def parse_ust_torino_html(html: str, base_url: str = UST_TORINO_HTML_URL) -> list[RawNotice]:
    """Estrae gli articoli dalla pagina WordPress HTML di UST Torino (evitando /feed/ che dà 403)."""
    soup = make_soup(html)
    main = soup.find("main") or soup
    items: list[RawNotice] = []
    seen: set[str] = set()

    for a in main.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        abs_url = urljoin(base_url, href).split("#")[0]
        if not _POST_URL_RE.search(abs_url):
            continue
        if abs_url in seen:
            continue
        title = " ".join(a.get_text(" ", strip=True).split())
        if len(title) < 10:
            continue
        seen.add(abs_url)

        parent = a.find_parent(["article", "div", "li"])
        ctx = " ".join(parent.get_text(" ", strip=True).split())[:350] if parent else title
        m_date = re.search(r"/torino/(\d{4}/\d{2}/\d{2})/", abs_url)
        pub_date = m_date.group(1).replace("/", "-") if m_date else ""

        items.append(
            RawNotice(
                source_type="ust_torino",
                source_id=abs_url,
                title=title,
                url=abs_url,
                school_name="UST Torino",
                provincia="TORINO",
                zone_key="torino_city",
                published_at=pub_date,
                snippet=ctx,
            )
        )
    return items


def parse_ust_torino_servizi_html(html: str, base_url: str = UST_TORINO_SERVIZI_URL) -> list[RawNotice]:
    """Estrae le righe aperte dalla tabella a 12 colonne del portale servizi.istruzionepiemonte.it."""
    soup = make_soup(html)
    items: list[RawNotice] = []
    seen: set[str] = set()
    clean_base = base_url.split("#")[0]

    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 10:
            continue

        cells = [" ".join(td.get_text(" ", strip=True).split()) for td in tds]
        school_code = cells[0].upper()
        if not school_code or "CODICE MECCANOGRAFICO" in school_code:
            continue

        school_name = cells[1]
        cdc = cells[2]
        cattedra = cells[3]
        durata = cells[5]
        pub_date = cells[6]
        stato = cells[8].lower()
        scadenza = cells[9]

        if stato != "aperto":
            continue

        inp = tds[7].find("input", attrs={"name": "progr"})
        progr = str(inp.get("value") or "").strip() if inp else ""
        if not progr:
            progr = hashlib.sha1(f"{school_code}|{cdc}|{pub_date}|{scadenza}".encode("utf-8")).hexdigest()[:10]

        url = f"{clean_base}#interpello-{progr}"
        if url in seen:
            continue
        seen.add(url)

        title = f"Interpello {cdc} – {durata}" if durata else f"Interpello {cdc}"
        detail_text = f"{school_code} {school_name} {cdc} {cattedra} {durata}"
        snippet = f"{school_name} · {cdc} · {durata} (scadenza {scadenza})"[:300]

        items.append(
            RawNotice(
                source_type="ust_torino",
                source_id=progr,
                title=title,
                url=url,
                school_code=school_code,
                school_name=school_name,
                provincia="TORINO",
                zone_key="torino_city",
                published_at=pub_date,
                deadline_hint=scadenza if scadenza and scadenza != "-" else "",
                snippet=snippet,
                detail_text=detail_text,
            )
        )
    return items


async def collect_ust_torino_split(
    client: httpx.AsyncClient,
) -> tuple[list[RawNotice], bool, list[RawNotice], bool]:
    """
    Raccoglie separatamente WordPress UST Torino e il portale servizi interpello2026.
    Restituisce `(wp_items, wp_ok, servizi_items, servizi_ok)`.
    """
    wp_items: list[RawNotice] = []
    wp_ok = False
    servizi_items: list[RawNotice] = []
    servizi_ok = False

    resp = await safe_get(client, UST_TORINO_HTML_URL, retries=1)
    if resp and resp.status_code == 200:
        wp_ok = True
        wp_items.extend(parse_ust_torino_html(resp.text, str(resp.url)))
    else:
        logger.warning("UST Torino pagina principale non raggiungibile (%s).", resp.status_code if resp else "ERR")

    # Fonte secondaria best-effort con timeout breve (10s)
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10, connect=6),
            headers=client.headers,
            follow_redirects=True,
        ) as short_client:
            resp2 = await safe_get(short_client, UST_TORINO_SERVIZI_URL, retries=0)
            if resp2 and resp2.status_code == 200:
                servizi_ok = True
                servizi_items.extend(parse_ust_torino_servizi_html(resp2.text, str(resp2.url)))
    except Exception as exc:
        logger.debug("UST Torino portale servizi non raggiungibile (best-effort): %s", exc)

    return wp_items, wp_ok, servizi_items, servizi_ok


async def collect_ust_torino(client: httpx.AsyncClient) -> tuple[list[RawNotice], bool]:
    """
    Raccoglie avvisi da UST Torino.
    Restituisce (items, primary_ok). Il portale servizi.* è best-effort e non causa errore se in timeout.
    """
    wp_items, wp_ok, servizi_items, _ = await collect_ust_torino_split(client)
    return wp_items + servizi_items, wp_ok
