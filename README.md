# Law Firm Email Discovery

A self-hostable pipeline for importing US law-firm records, discovering official websites, responsibly crawling verified websites, extracting publicly published professional business email addresses, checking syntax/DNS/MX, and exporting source-backed results.

The supported full-processing deployment is **Docker Compose on a local computer or Linux VPS**. It runs the API/dashboard, PostgreSQL, shared persistent import storage, and long-running crawler workers together. Standard Vercel serverless functions and AWS Amplify hosting alone do not replace the continuous worker; Vercel Daemons (beta) are a separate container-worker option with plan-specific quotas and no local persistent storage. Any cloud deployment must provide a durable PostgreSQL database and shared persistent import storage for API/worker services.

Designed to process 100,000+ firm records with streaming imports, indexed PostgreSQL lookups, bounded batches, durable jobs, lease recovery, and horizontally scalable workers. This is a capacity target, not a promise of 100,000 discovered emails. Actual results depend on source coverage, website availability, and published contact information.



## Engineering documentation

The README is the operator quick-start. The following documents provide the deeper context needed to maintain and safely extend the system:

- [AI handover](docs/AI_HANDOFF.md) — project goal, branch/PR context, known state, limitations, and recommended takeover steps.
- [Architecture and code map](docs/ARCHITECTURE.md) — services, data flow, database entities, durable jobs, crawler behavior, and module responsibilities.
- [Development and testing](docs/DEVELOPMENT.md) — Python setup, test commands, Docker smoke tests, database migrations, and safe change process.
- [Operations runbook](docs/OPERATIONS_RUNBOOK.md) — local startup, NYS import/enrichment, monitoring, review, CSV export, and recovery.
- [Data sources and responsible use](docs/DATA_SOURCES_AND_COMPLIANCE.md) — source coverage, provenance, OSM licensing context, crawler rules, and email-validation limits.
- [Project history](docs/PROJECT_HISTORY.md) — major implementation milestones and stacked pull-request structure.
- [Contributor/AI instructions](AGENTS.md) — repository invariants and data-protection rules for future coding agents.

## Features

- CSV, JSON array, JSON Lines, and single-object JSON ingestion with provenance.
- Conservative firm/attorney normalization and deduplication.
- Explicit websites plus optional OpenStreetMap and administrator-configured search discovery.
- Confidence-based automatic domain acceptance; weak and ambiguous matches are automatically skipped rather than blocking the pipeline.
- PostgreSQL `FOR UPDATE SKIP LOCKED` queue, leases, heartbeats, retries, pause/resume, and multiple workers.
- Shared persistent file storage so API uploads remain readable by independent workers.
- Robots-aware, rate-limited, resumable crawling of verified domains only.
- Extraction from `mailto`, visible text, JSON-LD, common obfuscations, Cloudflare email protection, contact metadata attributes, source markup, and bounded public PDF text.
- Automatic second-stage content verification of previously skipped OSM website candidates, with page-level identity and location checks before crawling.
- Strict syntax/DNS/explicit-MX filtering; at most one preferred, source-backed contact email per website; no SMTP mailbox probing.
- Fast-first crawling: check common contact pages before optional sitemap/Common Crawl expansion, stop after the first syntax/DNS/MX-qualified address, and skip repeat crawls for websites that already have one.
- Dashboard, audit/error views, suppression list, firm deletion, and streaming CSV export.
- SSRF guardrails for crawl requests and redirect hops, including blocking internal/non-public IP targets.

## Production-style local deployment (Windows + Docker Desktop)

### Prerequisites

1. Windows 10/11 with WSL2 enabled.
2. [Docker Desktop](https://www.docker.com/products/docker-desktop/) installed and running with the WSL2 backend.
3. At least 8 GB of available RAM; 16 GB is preferable when importing and crawling large datasets.
4. An operator email address to put in the crawler User-Agent.

### 1. Clone the repository

Open PowerShell:

```powershell
git clone https://github.com/rahil565665-afk/Email_Scrapper.git
cd Email_Scrapper
Copy-Item .env.example .env
notepad .env
```

### 2. Configure secrets

Generate three different random secrets. Run this command three times in PowerShell:

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

Put separate generated values into `.env`:

- `ADMIN_API_TOKEN`: first generated value (for authenticated API/script access).
- `DASHBOARD_SESSION_SECRET`: second generated value (signs the dashboard session cookie).
- `POSTGRES_PASSWORD`: third generated value. Use the hex output as-is; it is URL-safe for the Compose database connection.
- `DASHBOARD_PASSWORD`: choose a strong password you will use to sign in to the dashboard.
- `CRAWL_USER_AGENT`: set a monitored contact address, for example `LawFirmResearchBot/1.0 (+mailto:you@yourdomain.com)`.

Do not commit `.env` or share these secrets. The Compose file requires a non-empty `POSTGRES_PASSWORD` and refuses to start with its old insecure fallback.

You can leave `IMPORT_DIR` as `/data/imports` and `IMPORT_STORAGE_SHARED=false` in the file: Docker Compose deliberately overrides the shared-storage flag to true for both the API and worker containers because they mount the same named volume. Do not set that flag to true for Vercel or for separate processes that do not share the same directory.

### 3. Start the full stack

Start with one worker to verify the installation and keep resource use modest:

```powershell
docker compose up --build --scale worker=1 -d
docker compose ps
```

The stack contains:
- `db`: PostgreSQL with the persistent `postgres-data` volume.
- `api`: FastAPI and the protected dashboard.
- `worker`: long-running import, domain-discovery, and crawler process.
- `app-data`: shared persistent volume mounted at `/data` in both API and worker containers.

The API applies Alembic migrations before it starts. The API port is bound to `127.0.0.1` only; PostgreSQL is not exposed to the network.

Follow startup logs:

```powershell
docker compose logs -f api worker
```

Check the health endpoint:

```powershell
Invoke-RestMethod http://localhost:8000/health
```

A healthy response should report:
- `status: ok`
- `database: ok`
- `persistent_database: true`
- `shared_import_storage: true`

The worker may take a few seconds to publish its first heartbeat. Check the dashboard or click **Refresh workers** after the container starts.

### 4. Sign in and import data

Open [http://localhost:8000](http://localhost:8000) and sign in with `DASHBOARD_PASSWORD` from `.env` (not `ADMIN_API_TOKEN`).

Upload a CSV or JSON file. A useful CSV header is:

```csv
firm_name,attorney_name,bar_number,street_address,city,state,zip_code,phone_number,website,source_url
```

The importer also accepts common aliases such as `name`, `law_firm`, `address`, `phone`, and `website_url`.

For best first-run results, provide the official `website` column when your source dataset has it. Rows without websites are queued for domain discovery. OpenStreetMap discovery is optional and disabled by default; enable `OSM_ENABLED=true` in `.env` only if you want to use its public Overpass service, and keep its use modest. The optional configured JSON search API adapter is available through `DOMAIN_SEARCH_API_URL` and `DOMAIN_SEARCH_API_KEY`. No search-engine result pages are scraped and no domains are guessed from firm names.

The pipeline imports and normalizes rows, crawls explicitly supplied websites automatically, and discovers websites through configured public sources when a website is missing. Strong, unique matches are automatically accepted and crawled; weak or ambiguous matches are recorded as skipped and do not require manual review. Extracted addresses retain their source page. An MX record means the domain publishes mail routing; it does not prove an individual mailbox exists or will accept a message.

### Seed automatically from official New York public data (no CSV upload needed)

The generic CSV uploader also recognizes an uploaded official NYS Attorney Registrations export by its required header fields. When detected, it automatically uses the NYS office-level grouping and queues the same OpenStreetMap enrichment step. You can therefore either use the one-click collector above or upload a downloaded official NYS CSV; do not rename the column headers. The dashboard confirms when this format is detected.

The dashboard has a **Collect public New York law-office data** button. This is the first-party source workflow for starting with an empty database:

1. The worker downloads the official **NYS Attorney Registrations** dataset (dataset ID `eqw2-r5nb`) from the Socrata Open Data API in 50,000-row pages.
2. It keeps records with a company/office name and a New York office address, groups different attorneys at the same office using company name plus office location, and retains each attorney registration record for provenance.
3. After the attorney data import completes, the worker downloads the public New York OpenStreetMap PBF extract from Geofabrik. PyOsmium streams objects tagged `office=lawyer`; it does not load the full PBF into memory.
4. The matcher compares OSM office names and available city, address, phone, and ZIP evidence with the NYS office records. Strong, unique matches become verified domains and are queued for crawling automatically. Weak, ambiguous, social-profile, and directory matches are recorded as automatically skipped; no operator approval is required.
5. The existing crawler visits accepted websites within its configured page/depth limits and extracts only publicly published email addresses. Email results appear under **Discovered business emails** and can be exported as CSV.

Official source references:
- NYS Attorney Registrations: https://data.ny.gov/d/eqw2-r5nb
- NYS Socrata API: https://data.ny.gov/resource/eqw2-r5nb.csv
- Geofabrik New York OSM extract: https://download.geofabrik.de/north-america/us/new-york.html
- OpenStreetMap attribution: https://www.openstreetmap.org/copyright

**Important coverage limitations:** The NYS dataset contains attorney registration, company/office, address, phone, status, and admission fields. It does **not** contain a website or email column. It covers people admitted to the New York bar, including attorneys whose offices are outside New York; this workflow deliberately filters to records whose registered office state is NY. The OSM extract is a separate public map dataset and does not list every law office. A firm without a reliable OSM website match remains unmatched; the application does not invent a domain or email address. Accordingly, this workflow will not produce an email for every NYS registration.

The workflow is unattended after it is started: website matching, confidence decisions, crawling, email extraction, and CSV generation run in the background. A candidate that lacks sufficient evidence is safely skipped instead of waiting for manual approval. The first OSM download is a regional PBF file (about 0.5 GB at the time this workflow was added; size changes as the extract is updated). The completed NYS CSV is retained in the shared import volume for provenance; the temporary OSM PBF is removed after a successful enrichment run. A failed OSM enrichment retains the downloaded PBF so a retry does not need to download it again.

The NYS dataset page states that its records are public information under 22 NYCRR 118. Review the NY Open Data terms before commercial reuse. OpenStreetMap data is provided under the ODbL; preserve attribution and assess any share-alike obligations for derivative databases. Public availability does not itself authorize unrestricted marketing.

### 5. Operate the pipeline

Use the dashboard to start, pause, resume, stop, retry failed jobs, inspect automatically skipped website candidates (for diagnostics only), search results, and export unsuppressed contacts. No domain approval is required.

Useful PowerShell commands:

```powershell
# Check running services
docker compose ps

# Follow the API and worker logs
docker compose logs -f api worker

# Restart only the API and workers after a .env change
docker compose up -d --force-recreate api worker

# Add a second worker after confirming the first worker is stable
docker compose up -d --scale worker=2

# Stop the application but KEEP database and uploaded files
docker compose down
```

A second worker processes a different website in parallel; the queue still prevents two workers from crawling the same website at once. This increases overall multi-site throughput, not the request rate to any single firm's website. Watch Docker memory/CPU and PostgreSQL load before adding more workers. Keep the configured per-site request delay and robots policy intact.

Do not use `docker compose down -v` for routine shutdowns or updates: `-v` deletes the PostgreSQL and import-storage volumes.

### 6. Back up the database

From PowerShell, create a database backup:

```powershell
docker compose exec -T db pg_dump -U scraper scraper | Set-Content -Encoding ascii .\law-firm-discovery-backup.sql
```

The database backup does not include uploaded source files. The named `app-data` volume also needs a separate backup if you need to preserve source uploads for resumable imports.

### 7. Troubleshooting

| Symptom | What to check |
|---|---|
| Dashboard says PostgreSQL is not connected | `docker compose ps`, then `docker compose logs --tail=100 db api`. Confirm the database container is healthy. |
| Shared import storage is unavailable | Confirm API and worker are both started by this Compose project and both mount `app-data:/data`. |
| No live worker detected | Run `docker compose logs --tail=100 worker`; confirm at least one worker container is running. Click **Refresh workers** in the dashboard. |
| Database migration failed | Read API logs. Fix the reported issue before importing; do not delete the database volume. |
| Upload fails or is too large | Check `MAX_IMPORT_BYTES` in `.env` and available disk space. The application streams uploads in chunks. |
| Domain discovery returns no candidates | Check whether websites are already present in the source CSV. OSM is disabled by default and its data coverage is incomplete. |

## Local development without Docker

For unit tests or code changes, use Python 3.12+ and a local PostgreSQL instance for realistic concurrency tests. SQLite is supported for unit tests only; it is not the production database.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pytest -q
```

For a full local production-style run, use Docker Compose above rather than starting only `uvicorn`: the API alone cannot process queued imports or crawls without PostgreSQL, the shared import volume, and a live worker.

## API and operations

Management endpoints require the dashboard session or `X-Admin-Token`; `/health` and `/api/system/status` are operational status endpoints.

| Operation | Endpoint |
|---|---|
| Upload CSV/JSON | `POST /api/imports` (multipart `file`, optional `source_name`) |
| Statistics | `GET /api/stats` |
| Pause/resume/stop/start | `POST /api/pipeline/{pause,resume,stop,start}` |
| Retry failed jobs | `POST /api/jobs/retry-failed` |
| Inspect automatically skipped website candidates | `GET /api/domain-candidates?status=auto_skipped` |
| Manually assign a website | `POST /api/firms/{firm_id}/domain` |
| Browse firms/emails | `GET /api/firms`, `GET /api/emails` |
| Export unsuppressed contacts | `GET /api/export.csv` |
| Add suppression | `POST /api/suppressions` |
| Workers and errors | `GET /api/workers`, `GET /api/errors` |

## Provider boundaries and compliance

CSV/JSON files are the primary bulk-source interface, including state-bar datasets whose licensing and commercial terms permit use. OpenStreetMap Overpass and a configured JSON search API adapter are optional and disabled by default. Common Crawl may enrich URLs for an already verified domain; it is not a primary firm directory and does not provide archived email content for this pipeline. Check source licensing and commercial terms before use.

The crawler respects `robots.txt`, rate limits, source restrictions and HTTP retry headers. It does not bypass CAPTCHAs, authentication, paywalls, or IP restrictions, and it does not rotate proxies. It checks crawl destinations and redirect hops against the verified firm domain and rejects hosts resolving to non-public IP ranges. Only publicly displayed professional business contact data is collected. Public availability is not blanket permission for marketing; review CAN-SPAM and other applicable requirements. Suppressed contacts are excluded from exports.

## Scale check

Start with 500 real records, then 5,000, and only then benchmark the 100,000-record target. Generate a synthetic input file on Windows:

```powershell
python scripts/generate_test_dataset.py --rows 100000 --output "$env:TEMP\law-firms-100k.csv"
$env:IMPORT_BATCH_SIZE = "500"
python scripts/benchmark_import.py "$env:TEMP\law-firms-100k.csv"
```

Run the benchmark against the intended machine and PostgreSQL profile. Increase worker count only after measuring memory, database load, throughput, and crawl-policy compliance. Processing time and email yield depend on actual inputs and website responses; 100,000 firms does not guarantee 100,000 emails.
