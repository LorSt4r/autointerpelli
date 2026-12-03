<p align="center">
  <img src="assets/logo.svg" alt="AutoInterpelli" width="420">
</p>

<p align="center">
  <a href="https://github.com/LorSt4r/autointerpelli/actions/workflows/ci.yml"><img src="https://github.com/LorSt4r/autointerpelli/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/Python-3.12-3776ab?logo=python&logoColor=white" alt="Python 3.12">
  <img src="https://img.shields.io/badge/Docker-ARM64%20%7C%20AMD64-2496ed?logo=docker&logoColor=white" alt="Docker ARM64 | AMD64">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-PolyForm%20Noncommercial%201.0.0-blue" alt="PolyForm Noncommercial 1.0.0"></a>
</p>

An asynchronous, self-hosted public-sector ingestion and Telegram alerting engine for Italian school substitute teaching notices (*interpelli scolastici*, O.M. 88/2024). Built in Python 3.12 to run 24/7 inside a `≤384 MB` Docker container on Oracle Cloud ARM64 (`aarch64`).

---

## Why Build vs. Fork

Commercial trackers charge recurring fees while polling every 30 minutes with coarse province-only filters. Before building from scratch, ~45 existing open-source repositories in this niche were evaluated and ruled out for concrete architectural reasons:
- **Monolithic synchronous scraping & heavy headless browsers:** Selenium/Chromium pipelines exceed small ARM64 memory budgets.
- **No cross-source deduplication:** Separate JSON state files cause duplicate notifications whenever the same notice appears on both a school's *Albo Pretorio* and a regional *UST* portal.
- **No public API reverse-engineering or licensing clarity:** Existing scripts lacked support for heterogeneous school portals (Argo, Spaggiari, Nuvola) or carried no open-source license, while centralized portals rely on proof-of-work gates (Altcha) that this project deliberately respects and avoids.

**AutoInterpelli** consumes only public Open Data, RSS/JSON APIs, and public institutional pages via `asyncio` + `httpx`.

---

## Architecture

```mermaid
flowchart LR
    MIM["MIM Open Data CSV (SCUANAGRAFESTAT)"] --> DISC["Auto-Discovery & Connector Probing"]
    DISC --> COLL["7 Async Collectors (httpx + per-host Semaphore)"]
    COLL --> PDF["Lazy PDF Extraction (asyncio.to_thread + pypdf)"]
    PDF --> MATCH["DM 255/2023 Class, Geo & Deadline Parser"]
    MATCH --> DB["SQLite WAL (72h Cross-Source Dedup)"]
    DB --> BOT["Telegram Bot (Alerts, Reminders, Inline UI)"]
```

### Connectors & Core Modules
- **Discovery (`discovery.py`):** Downloads the Ministry of Education (`MIM`) Open Data CSV, filters target municipalities/provinces, sanitizes malformed URLs (prioritizing head-office `CODICEISTITUTORIFERIMENTO` rows and `.edu.it` fallbacks), and probes each school to bind the right collector.
- **7 Heterogeneous Collectors (`collectors/`):**
  - `argo_albo.py`: Public Argo Albo Pretorio RSS 2.0 & JSON API (`/online/{id}`) + pre-signed S3 PDF attachments across `SC`/`SG`/`SR` school codes.
  - `spaggiari_albo.py`: Dual table + Bootstrap card parser with dedicated `asyncio.Semaphore(1)` pacing for `HTTP 429/509` shared-proxy rate limits.
  - `nuvola_albo.py`, `wordpress_site.py` (`wp-json/wp/v2/posts`), `generic_html.py`, `ust_torino.py` (12-column live portal parser), `ust_trapani.py`.
- **Matching & Enrichment (`matching.py`, `pdf_reader.py`, `engine.py`):** Lazy PDF / `.pdf.p7m` download (5 MB cap) and prioritized multi-attachment extraction (up to 3 PDFs) with `pypdf`, local Italian **Tesseract OCR fallback** (`pdftoppm` + `tesseract-ocr-ita`) for scanned PDFs, SHA-256 SQLite caching (`pdf_cache`), exclusion of false positives, **D.M. 255/2023** subject-code normalization (`EEEE`, `ADEE`, `A011`, `A012`, `ADSS`), and `Europe/Rome` deadline parsing.
- **Persistence & Health (`db.py`, `Dockerfile`):** Thread-safe SQLite in WAL mode with idempotent migrations, 72-hour cross-source deduplication, per-chat preferences/muted schools, deadline reminder tracking, per-connector drift detection (`connector_runs` + `autointerpelli doctor`), and a Docker `HEALTHCHECK` verifying `last_scan_at` freshness.

---

## Verified Production Metrics

| Metric | Production Value |
| :--- | :--- |
| **Monitored Sources** | **153 state schools** + **2 regional UST portals** |
| **Throughput** | **~11,000 raw items/cycle** scanned in **~65 seconds** |
| **Polling Cadence** | Every **10 minutes** (3× faster than commercial 30-min trackers) |
| **Memory Footprint** | Enforced **`≤384 MB`** Docker `mem_limit` on Oracle Cloud ARM64 (incl. OCR) |
| **Cross-Source Dedup** | **72h window** in SQLite WAL (**101/136** duplicates filtered in benchmark) |
| **Automated Tests** | **32/32** `pytest` & `pytest-asyncio` unit tests passing |

---

## Quickstart

### 1. Configure Secrets & Zones
```bash
git clone https://github.com/LorSt4r/autointerpelli.git
cd autointerpelli
cp config.example.yaml config.yaml
cp .env.example .env
```
Create a bot with `@BotFather` to get `TELEGRAM_BOT_TOKEN`, retrieve your numeric Chat ID via `@userinfobot` (or by sending `/id` to your bot once running), and set both in `.env`. Customize `target_classes` and `zones` in `config.yaml`.

### 2. Run Locally with `uv` (Python 3.12+)
```bash
uv sync --locked
uv run autointerpelli discover
uv run autointerpelli scan --dry-run
uv run autointerpelli doctor
uv run autointerpelli run
```

### 3. Deploy with Docker Compose (ARM64 / AMD64)
```bash
mkdir -p data
docker compose up -d --build
docker compose logs -f
```
An alternative `systemd` unit file is also provided in [deploy/autointerpelli.service](deploy/autointerpelli.service).

<details>
<summary>Guida rapida in Italiano (per uso personale)</summary>

1. Clona il repository, poi copia i file di configurazione: `cp config.example.yaml config.yaml` e `cp .env.example .env`.
2. Crea un bot Telegram con `@BotFather` per ottenere il token (`TELEGRAM_BOT_TOKEN`), recupera il tuo Chat ID numerico con `@userinfobot` (oppure inviando `/id` al bot una volta avviato) e inseriscili in `.env` (`TELEGRAM_CHAT_IDS`).
3. Personalizza classi di concorso (`target_classes`) e comuni/province (`zones`) in `config.yaml`.
4. Avvia in produzione con `mkdir -p data && docker compose up -d --build` (oppure in locale con `uv run autointerpelli discover && uv run autointerpelli run`).
5. Comandi principali in chat: `/aperti`, `/ultimi`, `/salvati`, `/classi`, `/zone`, `/silenziate`, `/scan`, `/stato`, `/id`.

</details>

---

## License

This project is licensed under the **[PolyForm Noncommercial License 1.0.0](LICENSE)** (`Copyright (c) 2026 Lorenzo Vasile`).

- **Permitted:** You may use, copy, modify, and self-host this software for **personal, academic, or other noncommercial purposes** free of charge.
- **Restricted:** Commercial use (including operating a paid SaaS, reselling alerts, or bundling into a commercial product) is strictly prohibited without a separate commercial license. For commercial licensing inquiries, contact `lorenzovasile07@gmail.com`.
