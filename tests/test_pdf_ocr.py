"""Unit test per unwrap .pdf.p7m, priorità allegati multi-PDF, fallback OCR e cache SHA-256."""

import hashlib
import json

import httpx

from autointerpelli.collectors.argo_albo import enrich_argo_notice
from autointerpelli.db import Database
from autointerpelli.models import RawNotice
from autointerpelli.pdf_reader import _unwrap_pdf_bytes, extract_pdf_bytes, rank_pdf_urls, score_pdf_name


def test_unwrap_pdf_bytes_standard_p7m_and_invalid():
    raw_pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
    assert _unwrap_pdf_bytes(raw_pdf) == raw_pdf

    # Simulazione busta CAdES .pdf.p7m (header binario ASN.1 + firma in coda)
    p7m = b"\x30\x82\x05\x00\x06\x09*H\x86\xf7\r\x01\x07\x02" + raw_pdf + b"\xa0\x82\x01\x10SIG_BYTES"
    assert _unwrap_pdf_bytes(p7m) == raw_pdf

    assert _unwrap_pdf_bytes(b"<html>not a pdf</html>") == b""
    assert _unwrap_pdf_bytes(b"") == b""


def test_score_and_rank_pdf_urls():
    urls = [
        "https://school.edu.it/wp-content/uploads/informativa_privacy.pdf",
        "https://school.edu.it/wp-content/uploads/modello_domanda.pdf",
        "https://school.edu.it/wp-content/uploads/timbro_Interpello_ADEE.pdf",
        "https://school.edu.it/wp-content/uploads/avviso_supplenza.pdf",
    ]
    ranked = rank_pdf_urls(urls)
    assert ranked[0].endswith("timbro_Interpello_ADEE.pdf")
    assert ranked[1].endswith("avviso_supplenza.pdf")
    assert score_pdf_name("modello_domanda.pdf") < 0
    assert score_pdf_name("informativa_privacy.pdf") < score_pdf_name("modello_domanda.pdf")


async def test_extract_pdf_bytes_triggers_ocr_and_uses_sha256_cache(monkeypatch):
    db = Database(":memory:")
    fake_scanned_pdf = b"%PDF-1.4\n" + (b"0" * 15000) + b"\n%%EOF"
    ocr_calls = 0

    def fake_extract_sync(data: bytes, max_pages: int = 4) -> str:
        return ""

    def fake_ocr_sync(data: bytes, max_pages: int = 3, dpi: int = 150) -> str:
        nonlocal ocr_calls
        ocr_calls += 1
        return "AVVISO DI INTERPELLO classe di concorso ADEE scadenza 10/12/2026"

    monkeypatch.setattr("autointerpelli.pdf_reader._extract_pdf_sync", fake_extract_sync)
    monkeypatch.setattr("autointerpelli.pdf_reader._ocr_pdf_sync", fake_ocr_sync)
    monkeypatch.setattr("autointerpelli.pdf_reader.shutil.which", lambda name: f"/usr/bin/{name}")

    txt1, eng1 = await extract_pdf_bytes(fake_scanned_pdf, db=db)
    assert eng1 == "tesseract_ocr"
    assert "ADEE" in txt1
    assert ocr_calls == 1

    # Seconda chiamata sullo stesso PDF (anche dentro busta .p7m): hit su cache SHA-256, zero OCR
    p7m_wrapped = b"\x30\x82\x01\x00" + fake_scanned_pdf + b"TRAILING_SIG"
    txt2, eng2 = await extract_pdf_bytes(p7m_wrapped, db=db)
    assert txt2 == txt1
    assert eng2 == "tesseract_ocr"
    assert ocr_calls == 1

    digest = hashlib.sha256(fake_scanned_pdf).hexdigest()
    assert db.get_pdf_cache(digest) == (txt1, "tesseract_ocr")
    db.close()


async def test_enrich_argo_notice_ranks_attachments_handles_p7m_and_inline_pdf(monkeypatch):
    calls: list[str] = []
    fake_pdf = b"%PDF-1.4\n" + (b"X" * 12000) + b"\n%%EOF"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "/online/999" in url:
            return httpx.Response(
                200,
                json={
                    "descrizione": "Avviso pubblico",
                    "categoriaDenominazione": "Albo",
                    "allegati": [
                        {"nome": "modello_domanda.pdf", "uuid": "uuid-modello"},
                        {"nome": "timbro_interpello_ADEE.pdf.p7m", "uuid": "uuid-interpello"},
                    ],
                },
            )
        if "/allegati/uuid-interpello" in url:
            # Simula risposta inline PDF/.p7m senza passare da S3
            return httpx.Response(200, content=b"\x30\x82\x00" + fake_pdf, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    async def fake_extract_bytes(data: bytes, **kwargs):
        return "Interpello urgente ADEE entro il 12/12/2026 alle ore 10:00", "pypdf"

    monkeypatch.setattr("autointerpelli.collectors.argo_albo.extract_pdf_bytes", fake_extract_bytes)

    notice = RawNotice(
        source_type="argo_albo",
        source_id="999",
        title="Avviso selezione personale",
        url="https://example.org/?id=999",
    )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        ok = await enrich_argo_notice(client, notice, target_classes=["ADEE"])

    assert ok is True
    assert "ADEE" in notice.detail_text
    assert any("uuid-interpello" in c for c in calls)
    # Early-stop: non deve scaricare modello_domanda.pdf dopo aver trovato classe + scadenza
    assert not any("uuid-modello" in c for c in calls)


async def test_enrich_argo_notice_reads_second_interpello_pdf_when_both_score_positive(monkeypatch):
    calls: list[str] = []
    fake_pdf = b"%PDF-1.4\n" + (b"Y" * 12000) + b"\n%%EOF"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "/online/1000" in url:
            return httpx.Response(
                200,
                json={
                    "descrizione": "Interpelli multipli",
                    "categoriaDenominazione": "Albo",
                    "allegati": [
                        {"nome": "interpello_primaria_EEEE.pdf", "uuid": "uuid-1"},
                        {"nome": "interpello_sostegno_ADSS.pdf", "uuid": "uuid-2"},
                        {"nome": "modello_domanda.pdf", "uuid": "uuid-3"},
                    ],
                },
            )
        if "/allegati/" in url:
            return httpx.Response(200, content=fake_pdf, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    async def fake_extract_bytes(data: bytes, **kwargs):
        idx = len([c for c in calls if "/allegati/" in c])
        if idx == 1:
            return "Interpello EEEE scadenza 12/12/2026", "pypdf"
        return "Interpello ADSS scadenza 13/12/2026", "pypdf"

    monkeypatch.setattr("autointerpelli.collectors.argo_albo.extract_pdf_bytes", fake_extract_bytes)

    notice = RawNotice(
        source_type="argo_albo",
        source_id="1000",
        title="Pubblicazione interpelli",
        url="https://example.org/?id=1000",
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ok = await enrich_argo_notice(client, notice, target_classes=["EEEE", "ADSS"])

    assert ok is True
    assert "EEEE" in notice.detail_text
    assert "ADSS" in notice.detail_text
    assert any("uuid-1" in c for c in calls)
    assert any("uuid-2" in c for c in calls)
    assert not any("uuid-3" in c for c in calls)
