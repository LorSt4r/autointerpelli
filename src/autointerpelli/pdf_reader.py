"""Estrazione asincrona e sicura del testo da allegati PDF tramite pypdf."""

from __future__ import annotations

import asyncio
import io
import logging
import ssl

import httpx
from pypdf import PdfReader

logger = logging.getLogger(__name__)


def _extract_pdf_sync(data: bytes, max_pages: int = 4) -> str:
    """Estrae il testo dalle prime `max_pages` pagine di un PDF in memoria."""
    if not data.startswith(b"%PDF"):
        return ""
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                return ""
        chunks: list[str] = []
        for page in reader.pages[:max_pages]:
            txt = page.extract_text() or ""
            if txt.strip():
                chunks.append(txt.strip())
        return "\n".join(chunks)
    except Exception as exc:
        logger.debug("Impossibile estrarre testo PDF: %s", exc)
        return ""


async def fetch_and_extract_pdf_text(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int = 5_242_880,
    headers: dict[str, str] | None = None,
) -> str:
    """Scarica un PDF (con limite di dimensione e fallback TLS su certificati rotti) ed estrae il testo."""
    if not url or not url.startswith(("http://", "https://")):
        return ""

    data: bytes | None = None
    try:
        resp = await client.get(url, headers=headers, follow_redirects=True)
        if resp.status_code != 200:
            return ""
        if len(resp.content) > max_bytes:
            logger.debug("PDF troppo grande (%d bytes): %s", len(resp.content), url)
            return ""
        data = resp.content
    except httpx.ConnectError as exc:
        if isinstance(exc.__cause__, ssl.SSLError) or "SSL" in str(exc):
            try:
                async with httpx.AsyncClient(
                    verify=False,
                    timeout=client.timeout,
                    headers=client.headers,
                    follow_redirects=True,
                ) as insecure_client:
                    resp = await insecure_client.get(url, headers=headers)
                    if resp.status_code == 200 and len(resp.content) <= max_bytes:
                        data = resp.content
            except Exception:
                return ""
        else:
            return ""
    except Exception as exc:
        logger.debug("Errore download PDF %s: %s", url, exc)
        return ""

    if not data:
        return ""

    return await asyncio.to_thread(_extract_pdf_sync, data)
