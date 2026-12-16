# Backend image: API and the scheduler worker (same code, different command).
# Chromium is included because ingestion (the worker, and the admin "run pipeline"
# action in the API) crawls brand sites with Playwright.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DATA_DIR=/data

WORKDIR /app

# Dependencies first so code changes do not invalidate this layer.
COPY pyproject.toml ./
RUN mkdir -p autohub tools && touch autohub/__init__.py tools/__init__.py \
    && pip install -e . \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY alembic.ini ./
COPY autohub ./autohub
COPY tools ./tools

RUN useradd --system --uid 10001 --home-dir /app autohub \
    && mkdir -p /data && chown -R autohub /data /ms-playwright
USER autohub

EXPOSE 8001
# One worker on purpose: rate limits and anonymous quotas live in process memory (KI-06),
# so a second worker would double every limit. Scale by instance only after moving them out.
# FORWARDED_ALLOW_IPS (uvicorn reads it) must name the reverse proxy; see docs/DEPLOYMENT.md.
CMD ["uvicorn", "autohub.main:app", "--host", "0.0.0.0", "--port", "8001", "--proxy-headers", "--no-server-header"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=4).status == 200 else 1)"
