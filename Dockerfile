FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/app/data/autointerpelli.db \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN apt-get update && \
    apt-get install -y --no-install-recommends poppler-utils tesseract-ocr tesseract-ocr-ita && \
    rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.7 /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock README.md LICENSE config.example.yaml ./
COPY src ./src

RUN uv sync --locked --no-dev --no-editable && \
    useradd --create-home --shell /bin/bash appuser && \
    mkdir -p /app/data && \
    chown -R appuser:appuser /app

USER appuser

VOLUME ["/app/data"]

HEALTHCHECK --interval=5m --timeout=10s --start-period=5m --retries=3 \
    CMD python -c "import os, sqlite3, sys; from datetime import datetime, timezone; conn = sqlite3.connect(f'file:{os.environ.get(\"DB_PATH\", \"/app/data/autointerpelli.db\")}?mode=ro', uri=True, timeout=5); row = conn.execute(\"SELECT value FROM meta WHERE key='last_scan_at'\").fetchone(); dt = datetime.fromisoformat(row[0]) if row else None; dt = dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt; sys.exit(0 if dt and (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds() <= 2100 else 1)"

CMD ["autointerpelli", "run"]
