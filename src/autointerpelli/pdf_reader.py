"""Estrazione asincrona e sicura del testo da PDF (pypdf + unwrap .p7m + fallback OCR italiano + cache SHA-256)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import shutil
import ssl
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from pypdf import PdfReader

if TYPE_CHECKING:
    from autointerpelli.db import Database

logger = logging.getLogger(__name__)

_OCR_LOCK = threading.Lock()


def score_pdf_name(name_or_url: str) -> int:
    """Assegna un punteggio di priorità a un allegato PDF per leggere prima il bando rispetto a moduli/privacy."""
    s = (name_or_url or "").lower()
    score = 0
    if "interpell" in s:
        score += 10
    if any(k in s for k in ("avviso", "bando", "reclutament", "decreto_interpell")):
        score += 6
    if "timbro" in s:
        score += 2
    if any(k in s for k in ("modello", "modulo", "domanda", "autodichiarazion", "allegato_a", "allegato_b")):
        score -= 8
    if any(k in s for k in ("privacy", "informativa", "criteri", "graduazione", "vademecum", "regolamento")):
        score -= 10
    return score


def rank_pdf_urls(urls: list[str]) -> list[str]:
    """Ordina gli URL PDF per probabilità di contenere il testo dell'interpello (stable sort)."""
    return sorted(urls, key=score_pdf_name, reverse=True)


def _unwrap_pdf_bytes(data: bytes) -> bytes:
    """Restituisce i byte PDF puliti, estraendoli anche da eventuali buste firmate .pdf.p7m (CAdES)."""
    if not data:
        return b""
    if data.startswith(b"%PDF"):
        return data
    idx = data.find(b"%PDF-", 0, 65536)
    if idx == -1:
        return b""
    eof = data.rfind(b"%%EOF")
    end = eof + 5 if eof > idx else len(data)
    return data[idx:end]


def _extract_pdf_sync(data: bytes, max_pages: int = 4) -> str:
    """Estrae il testo dalle prime `max_pages` pagine di un PDF in memoria tramite pypdf."""
    clean = _unwrap_pdf_bytes(data)
    if not clean:
        return ""
    try:
        reader = PdfReader(io.BytesIO(clean), strict=False)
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


def _ocr_pdf_sync(pdf_bytes: bytes, max_pages: int = 3, dpi: int = 150) -> str:
    """Esegue OCR locale (pdftoppm + tesseract ita) su un PDF scansionato con concorrenza 1."""
    pdftoppm_bin = shutil.which("pdftoppm")
    tesseract_bin = shutil.which("tesseract")
    if not pdftoppm_bin or not tesseract_bin:
        return ""

    clean = _unwrap_pdf_bytes(pdf_bytes)
    if not clean:
        return ""

    with _OCR_LOCK:
        try:
            with tempfile.TemporaryDirectory(prefix="autointerpelli_ocr_") as tmpdir:
                tmp_path = Path(tmpdir)
                pdf_path = tmp_path / "input.pdf"
                pdf_path.write_bytes(clean)
                prefix = tmp_path / "page"

                proc = subprocess.run(
                    [pdftoppm_bin, "-png", "-r", str(dpi), "-f", "1", "-l", str(max_pages), str(pdf_path), str(prefix)],
                    capture_output=True,
                    timeout=25,
                    check=False,
                )
                if proc.returncode != 0:
                    logger.debug("pdftoppm rc=%s: %s", proc.returncode, proc.stderr[:200])
                    return ""

                pages = sorted(tmp_path.glob("page-*.png"))
                chunks: list[str] = []
                for img_path in pages:
                    res = subprocess.run(
                        [tesseract_bin, str(img_path), "stdout", "-l", "ita", "--psm", "6"],
                        capture_output=True,
                        text=True,
                        timeout=20,
                        check=False,
                    )
                    if res.returncode != 0:
                        res = subprocess.run(
                            [tesseract_bin, str(img_path), "stdout", "--psm", "6"],
                            capture_output=True,
                            text=True,
                            timeout=20,
                            check=False,
                        )
                    if res.returncode == 0 and res.stdout.strip():
                        chunks.append(res.stdout.strip())
                return "\n".join(chunks)
        except Exception as exc:
            logger.debug("OCR PDF fallito: %s", exc)
            return ""


async def extract_pdf_bytes(
    data: bytes,
    *,
    db: Database | None = None,
    allow_ocr: bool = True,
    max_pages: int = 4,
) -> tuple[str, str]:
    """
    Estrae testo da byte PDF (o .pdf.p7m) usando cache SHA-256, pypdf ed eventuale fallback OCR.
    Ritorna `(testo, engine)`.
    """
    clean = _unwrap_pdf_bytes(data)
    if not clean:
        return "", "none"

    digest = hashlib.sha256(clean).hexdigest()
    if db is not None:
        cached = db.get_pdf_cache(digest)
        if cached is not None:
            return cached

    txt = await asyncio.to_thread(_extract_pdf_sync, clean, max_pages)
    engine = "pypdf"
    ocr_ran = False

    if allow_ocr and len(txt.strip()) < 60 and len(clean) > 10_000:
        if shutil.which("pdftoppm") and shutil.which("tesseract"):
            ocr_ran = True
            ocr_txt = await asyncio.to_thread(_ocr_pdf_sync, clean, min(max_pages, 3))
            if len(ocr_txt.strip()) > len(txt.strip()):
                txt = ocr_txt
                engine = "tesseract_ocr"

    if db is not None and (txt.strip() or ocr_ran):
        db.set_pdf_cache(digest, txt, engine if txt.strip() else "ocr_empty")

    return txt, engine


async def fetch_and_extract_pdf_text(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int = 5_242_880,
    headers: dict[str, str] | None = None,
    *,
    db: Database | None = None,
    allow_ocr: bool = True,
) -> str:
    """Scarica un PDF (o .pdf.p7m, con limite di dimensione e fallback TLS) ed estrae il testo."""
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

    txt, _ = await extract_pdf_bytes(data, db=db, allow_ocr=allow_ocr)
    return txt
