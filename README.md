# Law Firm Email Discovery

A self-hostable pipeline for importing US law-firm records, discovering official websites, responsibly crawling verified websites, extracting publicly published professional business email addresses, checking syntax/DNS/MX, and exporting source-backed results.

Designed for 100,000+ records with streaming imports, indexed PostgreSQL lookups, bounded batches, durable jobs, lease recovery, and horizontally scalable workers. Throughput depends on the target database and hardware; the system does not assume every firm publishes an email address.

## Features

- CSV, JSON array, JSON Lines, and single-object JSON ingestion with provenance.
- Conservative firm/attorney normalization and deduplication.
- Explicit websites plus optional OpenStreetMap and administrator-configured search discovery.
- Confidence scoring and manual review for uncertain domain candidates.
- PostgreSQL `FOR UPDATE SKIP LOCKED` queue, leases, heartbeats, retries, pause/resume, and multiple workers.
- Robots-aware, rate-limited, resumable crawling of verified domains only.
- Extraction from `mailto`, visible text, JSON-LD, and clearly-obfuscated public email text.
- Syntax, DNS and MX assessment; no SMTP mailbox probing.
- Dashboard, audit/error views, suppression list, firm deletion, and streaming CSV export.

## Docker Compose quick start

1. Install Docker Engine and Docker Compose.
2. Copy `.env.example` to `.env`.
3. Set a long random `ADMIN_API_TOKEN`, a strong `POSTGRES_PASSWORD`, and a monitored contact in `CRAWL_USER_AGENT`.
4. Start the API and two workers:

```bash
docker compose up --build --scale worker=2 -d
```

5. Open `http://localhost:8000`, enter the admin token, and upload a CSV or JSON file.

Scale worker replicas without changing the schema:

```bash
docker compose up --scale worker=4 -d
```

PostgreSQL is the durable queue and database. Workers share the import volume. `CRAWL_GLOBAL_CONCURRENCY` caps active crawl jobs; `CRAWL_REQUEST_DELAY_SECONDS` controls the minimum delay between requests to a domain.

## Local development

Use Python 3.12+ and PostgreSQL for realistic concurrency tests. Install dependencies and configure `.env`:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
alembic upgrade head
uvicorn app.main:app --reload
```

In another terminal run `python -m app.worker`. SQLite is supported for local unit tests; PostgreSQL is required to verify `SKIP LOCKED` and advisory-lock behavior.

## API and operations

Management endpoints require `X-Admin-Token`; `/health` is public.

| Operation | Endpoint |
|---|---|
| Upload CSV/JSON | `POST /api/imports` (multipart `file`, optional `source_name`) |
| Statistics | `GET /api/stats` |
| Pause/resume/stop/start | `POST /api/pipeline/{pause,resume,stop,start}` |
| Retry failed jobs | `POST /api/jobs/retry-failed` |
| Review domain candidates | `GET /api/domain-candidates` |
| Manually assign a website | `POST /api/firms/{firm_id}/domain` |
| Browse firms/emails | `GET /api/firms`, `GET /api/emails` |
| Export unsuppressed contacts | `GET /api/export.csv` |
| Add suppression | `POST /api/suppressions` |
| Workers and errors | `GET /api/workers`, `GET /api/errors` |

Run `pytest -q`; lint with `ruff check .`; type-check with `mypy app`. See `ARCHITECTURE.md` for the data model and operational design.

## Provider boundaries and compliance

CSV/JSON files are the primary bulk-source interface, including state-bar datasets whose licensing and commercial terms permit use. OpenStreetMap Overpass and a JSON-compatible search API adapter are optional and disabled by default. Search-engine result pages are not scraped. A configured Common Crawl collection index may enrich URLs for an already-verified domain; it does not identify firms or supply archived email content.

The crawler respects `robots.txt`, rate limits, source restrictions and HTTP retry headers. It does not bypass CAPTCHAs, authentication, paywalls, or IP restrictions, and does not rotate proxies. Only publicly displayed professional business contact data is collected. Public availability is not authorization for unrestricted marketing; review CAN-SPAM and other applicable requirements. Suppressed contacts are excluded from exports.

## Scale check

Generate and benchmark a synthetic 100,000-row dataset on the intended PostgreSQL/VPS profile:

```bash
python scripts/generate_test_dataset.py --rows 100000 --output /tmp/law-firms-100k.csv
IMPORT_BATCH_SIZE=500 python scripts/benchmark_import.py /tmp/law-firms-100k.csv
```

The benchmark reports throughput and process peak RSS. Complete this on the target profile and run the PostgreSQL concurrency/lease tests before production. A successful MX lookup does not prove an individual mailbox exists or accepts email.
