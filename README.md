# AutoHub

AutoHub is a car research platform built on specifications taken from official manufacturer brochures. It finds brochures on brand websites, extracts structured specifications with an LLM, keeps every value's source (brochure, page, confidence), and serves them through a REST API, a search engine and an assistant that answers only from that data and shows its evidence.

**Stack:** Python 3.13 · FastAPI · SQLAlchemy 2 · PostgreSQL 18 with pgvector · Alembic · Gemini (`gemini-3.5-flash` extraction, `gemini-3.5-flash-lite` assistant, `gemini-embedding-001` embeddings; AI Studio or Vertex AI) · Playwright (crawling) · Next.js 15 + Tailwind 4 (frontend).

**Catalogue today:** 12 brands (Honda, Hyundai, Kia, Lexus, Mahindra, Maruti Suzuki, MG, Nissan, Renault, Tata, Toyota, Volkswagen) · 106 models · 1,319 active variants · about 74,000 spec values from 136 brochure versions · 115 spec definitions.

## What it does

- **Ingestion.** Brand adapters (Honda, Hyundai, Kia, Lexus, Mahindra, Maruti Suzuki, MG, Nissan, Renault, Tata, Toyota, Volkswagen) discover brochure PDFs on official sites under a polite crawl policy: `robots.txt`, per-host spacing, official domains only, TLS always verified. Downloads use conditional GET and a content-addressed store, so an unchanged brochure is never fetched or processed twice. Adapters also read each brand's published ex-showroom price range per model.
- **Extraction.** Each new brochure version is sent to the LLM with a schema built from the spec taxonomy (115 definitions, including a hybrid's total system power next to its engine and motor figures). Values are normalised to canonical units and written under a guarded rule: a weaker or emptier source never overwrites a better value, and every replacement is kept in history.
  - A brochure too large for one answer (Tata Harrier, Safari) is extracted in parts: the variant list first, then batches of variants, merged into one run.
  - A PDF over Gemini's 50 MB limit is sent as its page text; the same file published under two links is extracted once.
  - Variants are matched across brochures of a model even when worded differently ("Pure+ 1.2L Revotron 6MT" and "Pure + CNG 6MT", "ZX+ e:HEV" and "ZX+ 1.5L e:HEV Hybrid e-CVT"), and variants from an edition brochure carry the edition in their name ("#DARK").
  - A spec printed more than once keeps every value with its condition: "219 l (Rear seatback raised); 332 l (Rear seat folded)", "37 l (Petrol); 60 l (CNG)". When such wording is split from printed text it keeps no single main number, because the first figure may belong to another configuration.
- **Catalogue API.** Brands, models, variants, specs grouped by category, side-by-side comparison, news, images, plus admin endpoints for curation and pipeline runs.
- **Search.** Structured filters (fuel, transmission, price, any numeric spec), keyword, semantic (pgvector) and hybrid ranking (reciprocal rank fusion).
- **Assistant.** Turns a question into a validated query plan, retrieves evidence from the catalogue and brochure pages, and answers with citations. Anything the data doesn't contain is reported as missing rather than guessed.
  - A question about a fuel, gearbox or seat count is answered from the variants that have it; when none do, the answer says so ("The Bolero is sold only as a diesel") instead of reporting a data gap. A fuel or seat count named in the question is applied even when the planner leaves it out.
  - Equivalent keys are read in place of each other (an EV's motor power and its maximum power), and a comparison states which car wins ("longer than").
  - A question about a model reads the variants that have the asked value first, so an edition without it does not hide the answer. A strong hybrid named in the variant name is classed as a hybrid even when the brochure's fuel cell says only "Petrol"; a mild hybrid stays petrol.
  - A car outside the catalogue is named as not covered, with the list of covered brands.
  - Unit conversions (inches, feet, cm, PS, bhp) are computed in code and cited, never by the model.
  - Answers stream over SSE; logged-in users get private conversation history, and visitors without an account get two questions a day. See [Evaluation](#evaluation) for measured results.
- **Frontend.** Home, brands, model pages with a variant selector, spec tabs and prices, search with filters, compare, assistant, news, login/signup with profile editing, and an admin area (curation and pipeline runs). Checked at 390 px and 1440 px.
- **Security.** The app connects as a database role with row access only (no schema rights); migrations use the owner role. Passwords are hashed with argon2, admin links must be http(s), and unknown pages return a real 404.

## Layout

```
autohub/
  api/          v1 routes (/api/v1/...), V1-compatible legacy routes, response schemas
  assistant/    LLM provider seam, query plans, retrieval, answers, citation checks
  auth/         argon2 passwords, JWT, roles
  catalog/      catalogue queries and comparison
  core/         settings, logging, errors, pagination, rate limiting
  db/           SQLAlchemy models and session
  images/       image search provider, validation, primary selection
  ingestion/    adapters, fetcher, downloader, extraction, normaliser, writer
  jobs/         pipeline orchestrator (advisory lock), scheduler, dedicated worker (`python -m autohub.jobs.worker`)
  news/         news service
  search/       embeddings, indexer, structured/keyword/semantic/hybrid search
  specs/        taxonomy, units, guarded spec writer
  alembic/      database migrations
frontend/       Next.js app
deploy/gcp/     production Compose stack, Caddyfile, env template (see Deployment)
tools/          one-off and maintenance commands (see below)
tests/          unit, integration (PostgreSQL) and evaluation tests
```

## Running locally

Requirements: Python 3.12+, Docker, Node.js 20+.

```bash
# 1. Database (PostgreSQL + pgvector on 127.0.0.1:5433; also creates autohub_test).
#    First create .env at the repo root (git-ignored) with a password of your own:
#      AUTOHUB_DB_PASSWORD=<random value>
#      TEST_DATABASE_URL=postgresql://autohub:<same value>@127.0.0.1:5433/autohub_test
#    The password is applied when the data volume is first created; to change it later,
#    use ALTER ROLE and update both .env files.
docker compose up -d db

# 2. Backend
python -m venv autohub/venv
autohub/venv/Scripts/python -m pip install -e ".[dev]"      # bin/python on Linux/macOS
autohub/venv/Scripts/python -m playwright install chromium
autohub/venv/Scripts/python -m alembic upgrade head          # as the schema owner (MIGRATION_DATABASE_URL)
# App role without DDL rights; then set DATABASE_URL to postgresql://autohub_app:<that password>@...
AUTOHUB_APP_DB_PASSWORD=<random value> autohub/venv/Scripts/python -m tools.provision_app_role
autohub/venv/Scripts/python -m uvicorn autohub.main:app --port 8001

# 3. Frontend (http://localhost:3000)
cd frontend && npm install && npm run dev
```

Configuration is read from `autohub/.env` or `.env` at the repo root (both git-ignored):

| Variable | Required | Notes |
|---|---|---|
| `DATABASE_URL` | yes | the app role, e.g. `postgresql+psycopg2://autohub_app:<password>@127.0.0.1:5433/autohub_dev` (row access only) |
| `MIGRATION_DATABASE_URL` | for migrations | the schema owner (`autohub`); used by Alembic and `tools.provision_app_role`. Unset: Alembic uses `DATABASE_URL` |
| `SECRET_KEY` | yes | JWT signing key; use a long random value |
| `GEMINI_API_KEY` | for extraction, assistant, semantic search | without it those features report that they're unavailable |
| `GEMINI_USE_VERTEXAI` | no | `true` when `GEMINI_API_KEY` is a Vertex AI key: calls go to Vertex AI and are billed to that Google Cloud project. PDFs over 18 MB are then extracted from their page text (Vertex AI has no Files API) |
| `EXTRACTION_THINKING_LEVEL` | no | Gemini 3.x thinking level for brochure extraction: `minimal`, `low`, `medium` or `high` (unset: model default). Thinking tokens are billed as output |
| `EXTRACTION_FLEX` | no | `true` (Vertex AI only): extract on the Flex PayGo tier, about half price but slower |
| `EXTRACTION_RATE_LIMIT_ATTEMPTS` | no | Requests allowed while rate limited (HTTP 429, not a daily quota) before extraction stops (default 6); counted apart from `EXTRACTION_MAX_ATTEMPTS` |
| `EXTRACTION_RATE_LIMIT_BASE_DELAY_SECONDS` / `EXTRACTION_RATE_LIMIT_MAX_DELAY_SECONDS` | no | Exponential wait between rate-limited requests: base × 2ⁿ, capped (defaults 15 / 300: 15, 30, 60, 120, 240 s) |
| `SERPAPI_KEY` | for image search | optional |
| `CORS_ORIGINS` | no | default `http://localhost:3000,http://127.0.0.1:3000` |
| `SCHEDULER_ENABLED` | no | `true` runs the monthly pipeline (`PIPELINE_CRON`, default 03:00 UTC on the 1st) inside the API process; default off. In production run `python -m autohub.jobs.worker` as the single scheduler process instead |
| `ENVIRONMENT` | no | `production` disables `/docs`, `/redoc` and `/openapi.json` and refuses to start unless `CORS_ORIGINS` is https and not localhost. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) |
| `ASSISTANT_ANONYMOUS_QUESTIONS` | no | questions a visitor may ask per rolling 24 h without an account (default 2) |
| `EXTRACTION_TIMEOUT_SECONDS` / `EXTRACTION_MAX_ATTEMPTS` | no | per-request limits for brochure extraction (default 600 s, 2 attempts) |
| `NEXT_PUBLIC_API_URL` | no (frontend) | default `http://127.0.0.1:8001` |

Other settings (models, budgets, crawl delay, pool size) are listed in `autohub/core/settings.py`.

API docs: `http://127.0.0.1:8001/docs` (not served when `ENVIRONMENT=production`). Liveness: `/health`; readiness (database reachable and schema at the build's Alembic head): `/ready`.

## Commands

| Command | Purpose |
|---|---|
| `python -m autohub.jobs.pipeline [--brands hyundai] [--stages discover,download,extract] [--max-extractions N]` | Run ingestion. One run at a time; paid work is capped per run |
| `python -m tools.reindex` | Embed new or changed documents for search |
| `python -m tools.validate_images` | Check stored image URLs over HTTP and pick a primary per model |
| `python -m tools.renormalize_specs [--all] [--commit]` | Re-parse stored numbers after a parser fix; `--all` also rewrites numbers that now parse differently (dry run by default) |
| `python -m tools.clean_variants [--commit]` | Repair variants: fill missing fuel/gearbox codes, retire superseded V1 rows, name edition variants, merge duplicates worded differently (dry run by default) |
| `python -m tools.independent_eval [--holdout FILE] [--only ids]` | Independent black-box evaluation of the assistant over the HTTP API, against answers read from the brochures (needs `AUTOHUB_EVAL_EMAIL` / `AUTOHUB_EVAL_PASSWORD` and a running API; uses the live LLM) |
| `.venv-eval/Scripts/python -m tools.ragas_eval [--holdout FILE] [--dry-run]` | Ragas evaluation of free-text answers and retrieval (faithfulness, context recall/precision, factual correctness), black box over the HTTP API; runs in its own venv, see [Evaluation](#free-text-answers-ragas) |
| `python -m tools.run_adversarial_eval` / `python -m tools.run_rag_eval` | Earlier evaluations with answers taken from the database (they check grounding, not whether the stored data is right) |
| `python -m tools.reextract extract\|write [--brands ...] [--models ...] [--force] [--commit]` | Extract brochures under the current prompt and write them in a second, dry-run-by-default step; `--force` extracts named models again |
| `python -m tools.provision_app_role` | Create/update the app database role (row access only; password from `AUTOHUB_APP_DB_PASSWORD`) |
| `python -m tools.make_admin <email>` | Promote a user to admin (roles cannot be changed through the API) |
| `python -m tools.migrate_sqlite_to_postgres` | One-off: migrate V1 SQLite data, with a validation report |
| `python -m tools.import_v1_brochures` | One-off: import brochure PDFs V1 already downloaded |

## Checks

```bash
python -m pytest -q          # needs the database and TEST_DATABASE_URL; tests only touch autohub_test
python -m ruff check . && python -m ruff format --check .
python -m mypy autohub tools
cd frontend && npm run typecheck && npm run lint && npm run build
```

To run a production build next to a running `next dev`, give it its own output folder (`NEXT_DIST_DIR=.next-verify` for both `next build` and `next start`). Both writing to `.next` corrupts it.

## Deployment

Target: one Compute Engine VM (Docker Compose + Caddy for HTTPS) with Cloud SQL for PostgreSQL. Full runbook, costs and cut-over steps: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

- `Dockerfile` (API and worker, same image, includes Chromium for ingestion) and `frontend/Dockerfile` (Next.js standalone; `NEXT_PUBLIC_API_URL` is a required build argument because it is inlined into the browser bundle). Both run as non-root.
- `deploy/gcp/docker-compose.prod.yml`: `api`, one `worker` (the only scheduler), a one-shot `migrate` service using the schema-owner role, `frontend`, Caddy and the Cloud SQL Auth Proxy.
- Run exactly one API instance with one uvicorn worker: rate limits and anonymous assistant quotas are in process memory (KI-06).
- `GET /health` is liveness; `GET /ready` returns 503 until the database answers and the schema is at the Alembic head, so run `migrate` before starting `api`.
- `SCHEDULER_ENABLED` now defaults to `false`. A deployment that relied on the API running the monthly pipeline must set it to `true` or run the worker.
- CI (`.github/workflows/ci.yml`) runs ruff, mypy and pytest against pgvector Postgres, the frontend lint, typecheck and build, and a secret scan.
- Not yet exercised end to end on GCP: Caddy/HTTPS routing, the Auth Proxy, Cloud SQL extensions and backup restore. Do a dry run on a scratch project first.

## Evaluation

`python -m tools.independent_eval` is the evaluation to trust. It is built so that it cannot agree with the app by construction:

- **Answers from outside the app:** every expected value was read by hand from the brochure PDF and names its source line; none comes from the database or the extraction, so a wrongly extracted value fails.
- **Black box:** questions go to `POST /api/v1/assistant/ask` as a signed-in user, follow-ups continue the conversation, and the package imports nothing from `autohub` (a test enforces it).
- **The user's view:** every answer segment and "missing" note is graded, not only the parts the app labels as facts. Outcomes are correct, wrong, abstained or error, and errors count as failures.
- **Frozen:** reports pin the sha256 of the gold set and grader, and saved answers are never re-scored.
- **Held out:** `--holdout FILE` adds items kept outside git; they are scored separately and their questions and answers are never printed.

101 visible items cover all twelve brands: lookups, typos and Hinglish, near-identical model names, false premises, cars outside the catalogue, prompt injection, follow-ups, unit conversion and specs printed more than once. A further 116 items are held out; none of the fixes was tuned on them.

Results on 2–10 Dec 2026 (`gemini-3.5-flash-lite`, dev catalogue, 0 errors):

| Run | All | Visible | Held out |
|---|---|---|---|
| Before the v2.4 fixes | 37/50 (74%) | 74% | – |
| v2.4 | 63/66 (95%) | 51/52 (98%) | 12/14 (86%) |
| v2.4 code, larger sets (eight brands) | 153/166 (92%) | 62/66 (94%) | 91/100 (91%) |
| v2.5 (eleven brands) | 178/190 (94%) | 81/82 (99%) | 97/108 (89.8%) |
| v2.6 | 188/196 (96%) | 88/88 (100%) | 100/108 (92.6%) |
| v2.7 (twelve brands, Lexus added) | 206/217 (95%) | 100/101 (99%) | 106/116 (91%) |
| v2.8 | 208/217 (96%) | 100/101 (99%) | 108/116 (93.1%) |

v2.6 reads units the parser used to leave as wording (engine speed in s-1, angles in radians, ranges, fuel splits, paired PS (kW) headings), fixes six strong hybrids that were stored as petrol, and picks variants that hold the asked value. The remaining held-out failures are on specs printed more than once, engine-specific figures, a unit conversion, a false premise and one messy wording. Median latency is 2.9 s at about 5,500 tokens per question.

v2.7 adds Lexus (13 visible and 8 held-out items), a total system power spec for hybrids, and keeps a follow-up that names no car on the conversation's car. Its one visible miss is a comparison answered correctly (273 kW against 181 kW) in wording the gold item does not accept; the item was left as written. The run came before the square-bracket heading fix below. Median latency is 2.7 s.

v2.8 reads brochure pages for lookups and comparisons as well as spec rows, and matches an engine size given in litres. Median latency is 3.0 s at about 7,000 tokens per question. The run predates two later changes in this release (complete model listings and minimum-price questions), which are covered by tests with a fake LLM and have not been measured against the live model.

### Free-text answers (Ragas)

The independent evaluation grades numbers. `tools.ragas_eval` covers what it cannot: prose answers (features, descriptions, comparisons, false premises) and retrieval on its own. It uses the same black-box client and the same rules (references written from the brochures, errors score 0, a held-out file that is never printed) and scores each answer with [Ragas](https://docs.ragas.io) metrics, judged by `gemini-3.5-flash`:

- **faithfulness:** every claim in the answer is supported by the passages the API returned;
- **context recall / precision:** the passages contain what the brochure says, ranked near the top (precision over the top 10);
- **factual correctness:** the answer agrees with the brochure reference.

The judge is an LLM, so its scores are a signal to check against hand labels, not ground truth. Ragas is not an app dependency: it runs in its own venv and sends no telemetry.

```bash
uv venv .venv-eval --python 3.12
uv pip install --python .venv-eval -r tools/ragas_eval/requirements.txt
.venv-eval/Scripts/python -m tools.ragas_eval --dry-run --limit 3        # API only, no judge calls
.venv-eval/Scripts/python -m tools.ragas_eval --holdout data/eval/ragas_holdout.json
```

It needs `AUTOHUB_EVAL_EMAIL` / `AUTOHUB_EVAL_PASSWORD`, a running API, and `GEMINI_API_KEY` (with `GEMINI_USE_VERTEXAI=true` for a Vertex AI key) for the judge.

The earlier evaluations (`tools.run_rag_eval`, 44 items, and `tools.run_adversarial_eval`) take their answers from the database at run time. They measure grounding and refusal, but they cannot catch a wrong stored value, so their scores are not a measure of correctness.

## Data and sources

- Specifications are only as complete as the brochures that have been extracted. Values that came over from V1 and aren't confirmed by a brochure yet are labelled "Unverified (legacy)".
- Images are found by search and belong to their owners; each image shows its source.
- A brochure that prints several values for one spec (per fuel type, per gearbox, seats up or folded) keeps every value with its condition. A value printed without a unit is kept as wording, never given an assumed unit; a unit printed only in the table heading is used, including a paired heading such as "PS (kW)" over "115 (85)" or "kW [PS]" over "93 [126]", which is kept only when the two figures agree.

## Known limitations

- Extraction and embeddings are paid Gemini calls (Vertex AI or AI Studio). Runs are capped, and a prompt change re-extracts only the brochures named with `tools.reextract --force`.
- The model page's key-spec tile shows the range of the main number only (Jimny boot: "219 l"); the variant spec table shows every value with its condition.
- MG models have no prices: the MG adapter has no price source yet. The Nissan X-Trail has no price on Nissan's site.
- Skoda is not covered: its brochures sit behind a lead form.
- Lexus is the only luxury brand covered. Mercedes-Benz, Audi, Volvo, BMW and Mini refuse the crawler at their CDN (this is not worked around), Land Rover and Porsche publish specifications only in a configurator or as web pages, and Jaguar's Indian site lists no models.
- Some brochures list engine/gearbox combinations rather than trims (Tata Punch, Mahindra Thar), so those models show powertrain rows instead of trim names.
- Tata models have no images yet; image search needs a SerpApi budget.
- Tata's `cars.tatamotors.com` served an expired TLS certificate when last checked, and TLS verification is never disabled; the adapter uses the official `tata.cars` site instead.
- Mahindra's XUV400 page is disallowed by the site's `robots.txt` and is skipped.
