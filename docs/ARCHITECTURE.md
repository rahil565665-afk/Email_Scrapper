# Architecture and code map

## 1. System purpose

Law Firm Email Discovery is a provenance-oriented data pipeline, not a general-purpose email verifier or a guaranteed directory of every law firm.

It takes source records, normalizes firms and office locations, discovers candidate official websites, accepts only verified domains, crawls permitted public pages, extracts displayed business email addresses, evaluates syntax/DNS/MX, and makes source-backed records available for review and CSV export.

The New York path is deliberately split into two independent public datasets:

- NYS Attorney Registrations provides attorney registration and office/company information.
- OpenStreetMap provides separately mapped lawyer-office objects and, where contributed, website tags.

Neither source alone provides a complete firm-to-website-to-email directory.

## 2. Runtime topology

The supported full-processing topology is Docker Compose:

```mermaid
flowchart TB
    Browser[Operator browser] --> API[FastAPI API and protected dashboard]
    API --> DB[(PostgreSQL)]
    API --> Shared[(app-data volume: /data)]
    Worker[Long-running worker process] --> DB
    Worker --> Shared
    Worker --> NYS[NYS Socrata public API]
    Worker --> OSM[Geofabrik New York OSM PBF]
    Worker --> Websites[Accepted firm websites]
```

| Component | Responsibility | Important boundary |
|---|---|---|
| `db` | PostgreSQL 16 database | Persistent named volume; not exposed publicly by Compose. |
| `api` | FastAPI routes, authentication, dashboard, imports, status and export | Writes uploaded/import files to the shared volume and queues jobs. It does not run the long-lived queue loop. |
| `worker` | Polls durable jobs, imports, downloads NYS/OSM data, matches websites, crawls and records results | Must remain running and mount the same `app-data:/data` volume as the API. |
| `app-data` | Shared source/import files, including resumable downloads | Do not delete during a routine stop or update. |
| `postgres-data` | Database state | Do not remove with `docker compose down -v`. |

The Compose API waits for PostgreSQL health and applies Alembic migrations before Uvicorn starts. The worker waits for the API health check before starting.

### Vercel boundary

The repository also contains a Vercel-compatible FastAPI/dashboard path. Vercel serverless functions have an ephemeral filesystem and do not keep a long-running worker process alive. They can serve the protected dashboard/control plane, but they are not the full NYS import + OSM PBF + crawl deployment. The production-style processing path remains Docker Compose (or an equivalent host that provides persistent PostgreSQL, shared storage, and a continuously running worker).

## 3. End-to-end data flow

```mermaid
flowchart TD
    A[Official NYS CSV or operator CSV/JSON] --> B[SourceImport]
    B --> C[Streaming/batched ingestion]
    C --> D[Firm office grouping]
    C --> E[SourceRecord and Attorney provenance]
    D --> F[Domain discovery / NYS OSM enrichment]
    F --> G{Strong unique evidence?}
    G -->|Yes| H[Verified Domain]
    G -->|No| I[DomainCandidate auto_skipped]
    H --> K[Durable crawl job]
    K --> L[Robots-aware bounded crawler]
    L --> M[CrawledPage and EmailObservation]
    M --> N[Email + syntax/DNS/MX status]
    N --> O[Dashboard search and CSV export]
    P[SuppressionEntry] --> O
```

### Import and provenance

- `SourceImport` represents an uploaded or downloaded source operation and tracks processing status and checkpoints.
- `SourceRecord` preserves the raw source row, source identity, row number, source URL, and associated firm.
- `Firm` represents a firm/office identity after normalization and grouping.
- `Attorney` preserves attorney-level identity such as bar number and links to its source record.
- The NYS importer groups attorney registrations at an office level; bar registration numbers identify attorneys and must not be used as the sole firm grouping key.
- Importers work in bounded batches and persist processed-row checkpoints so a failed import can resume rather than restart from the beginning.

### Domain discovery and verification

There are two discovery paths:

1. Generic discovery providers in `app/discovery.py`: optional Overpass/OpenStreetMap lookup and an optional administrator-configured JSON search API.
2. The NYS-specific statewide path in `app/nys_source.py`: a streamed Geofabrik OSM PBF scan that matches lawyer offices against the imported NYS firm index.

A website candidate is normalized and scored using firm-name similarity and available location, address, phone, and ZIP evidence. A strong, unique match is accepted automatically, creates or reuses a verified `Domain`, and queues a crawl. Weak, ambiguous, social-profile, and directory candidates are marked `auto_skipped` with a reason; they do not block processing or require human review. Only a supplied website or an automatically accepted candidate is crawled.

### NYS-to-OSM workflow

1. `POST /api/sources/new-york` creates a `SourceImport` record and queues an `nys_download` job.
2. The worker downloads the Socrata CSV in pages of 50,000 rows, validates the required columns, writes a temporary file, and atomically publishes the finished CSV.
3. The normal import job creates firm-office groups, attorney records, and source-record provenance.
4. Completion queues `nys_osm_enrich`.
5. The worker downloads the New York Geofabrik PBF. Byte-range support, exact content-range validation, identity encoding, retry limits, and a retained `.part` file support interrupted transfers.
6. PyOsmium streams `office=lawyer` objects. The matcher compares names and available location/business evidence against NYS office rows.
7. Strong, unambiguous matches create/reuse verified domains and enqueue crawls automatically. Low-confidence or ambiguous matches are retained as `DomainCandidate` rows with `review_status=auto_skipped` and an evidence-based skip reason.
8. The crawler extracts email addresses only from public website content. The dashboard exposes discovered results and CSV export.

The PBF is not loaded wholesale into memory. Keep the resumable download and streaming scan behavior when refactoring this path.

## 4. Durable job processing

The job queue is stored in PostgreSQL (`CrawlJob`), not held only in process memory.

Known job types:

- `nys_download` — download the official NYS CSV.
- `import` — parse and persist an uploaded/downloaded CSV or JSON dataset.
- `nys_osm_enrich` — scan the NY OSM PBF and match office websites.
- `discover` — run the generic discovery providers for a firm.
- `crawl` — crawl a verified domain.

The worker flow is implemented in `app/worker.py`; queue claims, heartbeats, leases, retry policy, and pipeline mode are implemented in `app/jobs.py`.

Important behavior:

- Jobs move through queued/running/retryable/completed/failed states; cancelled is also used by operator controls.
- Dedupe keys prevent duplicate logical jobs. Re-enqueueing a failed/cancelled key resets it for another attempt.
- PostgreSQL claims use transaction locking and `FOR UPDATE SKIP LOCKED`; the claim path also uses an advisory transaction lock.
- Workers publish heartbeats and renew job leases while work is in progress.
- An expired lease is returned to the retryable queue and a corresponding error record is written.
- Retryable failures use bounded backoff and respect the configured maximum attempts. Non-retryable failures become failed.
- Pipeline mode (running/paused/stopped) controls whether new work is claimed. A paused/stopped pipeline can have a healthy but idle worker.
- The dashboard's historical error list is not identical to the current failed-job count.

PostgreSQL behavior is important here. SQLite-backed unit tests are useful for business logic but do not prove PostgreSQL concurrency, advisory-lock, or production transaction behavior.

## 5. Crawl and extraction behavior

The crawler (`app/crawler.py`) is intentionally bounded and conservative:

- It starts from a verified domain and restricts requests and redirects to that domain.
- An HTTPX request hook validates each redirect/request target.
- Only HTTP(S) is allowed; URL credentials, IP literals, non-standard ports, and DNS results containing non-public addresses are blocked.
- It reads robots policy, follows permitted same-domain pages, applies page/depth/response-size/request-time limits, and retries transient responses according to the configured policy.
- URL normalization rejects static assets (images including WebP/SVG, stylesheets, scripts, fonts, audio/video, archives, and office documents) before they enter the queue. Older queued asset links are skipped before an HTTP request; public PDFs remain eligible for bounded text extraction.
- Fast-first order: seed the conventional contact/team paths and process those before requesting sitemap documents. The crawler defers sitemap lookup until the first `CRAWL_FAST_PAGE_LIMIT` pages (default 4) have failed to yield a fully syntax/DNS/MX-qualified contact. If the queue empties sooner, it can use the sitemap as a fallback after the pages already checked.
- Sitemap fallback is bounded by `CRAWL_SITEMAP_TIMEOUT_SECONDS` (default 4 seconds per document), `CRAWL_SITEMAP_MAX_DOCUMENTS` (default 2 documents), and `CRAWL_SITEMAP_MAX_URLS` (default 50 URLs). It retains the existing response-size, same-domain, and robots checks.
- Email candidates on a page are ranked toward general-business contacts, then client-intake, other/unclassified, departmental, and named-professional addresses. The crawler continues past invalid, suppressed, no-MX, or inconclusive candidates. As soon as one candidate passes syntax validation, DNS resolution, and explicit MX checks, the crawler stores its source observation and stops that site's crawl. Remaining queued URLs for that domain are closed as skipped with an explanatory reason; no continuation is scheduled for those URLs.
- A site with an existing unsuppressed observation that already passes syntax, resolved-DNS, and MX checks is skipped before robots/page requests during later refresh jobs. A suppressed prior result does not satisfy this fast path.
- The configured request delay is preserved before the first page request (after robots retrieval), between subsequent page requests, and between sitemap-document requests. No parallel requests are issued to an individual website.
- Each crawl job still handles at most `CRAWL_MAX_PAGES` pages (default 20). If eligible same-domain URLs remain queued after a batch, the worker automatically queues a uniquely keyed continuation job. A blocked site root closes its queued URLs rather than generating endless blocked continuations. The queue allows only one active crawl job per registrable website, even when the same website is attached to different firm records or multiple workers are running.
- A missing `robots.txt` (ordinary 4xx such as 404) is treated as an empty rules file; 401/403 and transient server/rate-limit failures remain restricted or retryable as implemented.
- Optional Common Crawl URL-index enrichment is attempted only after the ordinary crawl did not find a verified email and its normal URL queue is exhausted. It is skipped when an email was already found or ordinary pages remain queued; it is not a replacement firm directory and does not provide archived email bodies.
- Crawl results and worker logs include stage durations (`robots_seconds`, `sitemap_seconds`, `page_fetch_seconds`, `email_validation_seconds`, `duration_seconds`, `page_requests`) plus worker queue-wait and total job runtime. These distinguish slow website/network responses from DNS validation or time spent waiting behind other website jobs.

`app/extraction.py` extracts from:
- `mailto:` links,
- JSON-LD,
- visible page text,
- clearly obfuscated public text such as `name [at] firm [dot] com`.

Each extraction has a method, confidence score, category, original representation, and context snippet. The crawler stores page and observation evidence so an address can be traced to the source page.

## 6. Email validation and export

`app/validation.py` checks:
- syntax using `email-validator`,
- DNS resolution,
- MX presence or absence, including Null MX handling.

It does **not** perform SMTP mailbox probing. A valid syntax result or MX record does not prove that a named mailbox exists or accepts mail. DNS timeouts and inconclusive outcomes remain unknown rather than being presented as confirmed mailbox validity.

The export route is `GET /api/export.csv`. It streams the current email results, deduplicates repeated observations for the same email/firm pairing, preserves the same shared address when associated with different firms, and excludes suppressed addresses. If no email records have been discovered, the export can contain only the CSV header; that is not evidence that discovery succeeded.

## 7. Database model map

| Model | Purpose |
|---|---|
| `SourceImport` | Import source, file path/format, progress, status and error. |
| `Firm` | Normalized firm/office identity, address, phone and optional website. |
| `SourceRecord` | Raw row and source provenance for a firm. |
| `Attorney` | Attorney identity and optional bar registration number linked to a firm/source row. |
| `DomainCandidate` | Website candidate plus score/evidence and automatic disposition (`accepted`, `auto_skipped`, or legacy review status). |
| `Domain` | Accepted/verified website and discovery evidence for a firm. |
| `CrawlJob` | Durable import/discovery/enrichment/crawl job queue. |
| `CrawlUrl` | URL queue/state for crawling a domain. |
| `CrawledPage` | Content/source-page metadata retained for evidence. |
| `Email` | Normalized email identity and validation fields. |
| `EmailObservation` | Evidence connecting an extracted email to a firm/source page. |
| `SuppressionEntry` | Addresses that must be excluded from exports. |
| `ErrorLog` | Historical job/source errors with categories and retry metadata. |
| `WorkerHeartbeat` | Worker liveness and current job. |
| `PipelineState` | Global running/paused/stopped mode. |
| `AuditEvent` | Operator actions and important administrative events. |

The canonical SQLAlchemy definitions are in `app/models.py`; schema history is in `migrations/`.

## 8. Source-code map

| Path | Responsibility |
|---|---|
| `app/main.py` | FastAPI routes, dashboard delivery, signed dashboard sessions, admin auth, readiness/status, imports, NYS seed endpoint, pipeline controls, review, suppressions, errors, and export. |
| `app/config.py` | Environment-backed settings and production configuration validation. |
| `app/db.py` | SQLAlchemy engine, session factory, and request DB dependency. |
| `app/models.py` | SQLAlchemy models, indexes, foreign keys, and uniqueness constraints. |
| `app/ingestion.py` | CSV/JSON parsing, canonicalization, firm grouping, provenance persistence, batch checkpoints, and job enqueueing. |
| `app/normalize.py` | Name/address/phone/state/ZIP/URL/domain normalization and identity-key construction. |
| `app/nys_data.py` | NYS constants, source header detection, NYS record canonicalization/filtering, office identity, and OSM tag extraction. |
| `app/nys_source.py` | Socrata pagination, PBF download/resume, PyOsmium scan, NYS/OSM match ranking, automatic candidate decisions, legacy-pending resolution, metrics, and enrichment persistence. |
| `app/discovery.py` | Optional Overpass and configured-search adapters, candidate scoring, and confidence rules. |
| `app/worker.py` | Worker main loop, import/discovery/enrichment/crawl job dispatch, one-time legacy candidate resolution, lease keeper, and heartbeat updates. |
| `app/jobs.py` | Job claim, lock/lease recovery, retry/backoff, completion/failure, heartbeat, and pipeline mode. |
| `app/crawler.py` | Robots-aware, bounded same-domain crawler, URL scheduling, SSRF protection, page capture, email extraction integration, and observations. |
| `app/extraction.py` | HTML email extraction, representation cleanup, obfuscation parsing, categorization, and confidence assignment. |
| `app/validation.py` | Syntax, DNS, and MX assessment. |
| `app/commoncrawl.py` | Optional Common Crawl URL-index seeding for verified domains. |
| `dashboard/index.html` | Operator dashboard UI and client-side actions. |
| `migrations/` | Alembic schema migrations. |
| `tests/` | Unit and regression tests. |
| `scripts/` | Synthetic-data generation and import benchmarking utilities. |

## 9. Configuration boundaries

Configuration is defined in `app/config.py` and illustrated in `.env.example`.

- Production mode validates long random auth/session secrets, a non-placeholder PostgreSQL connection, a real monitored crawler contact in the user-agent, and shared import storage.
- Compose overrides `IMPORT_STORAGE_SHARED=true` for API and worker because both mount the same volume. The example file's default false is intentional outside that shared-volume Compose deployment.
- NYS Socrata does not require a paid API key; `NYS_SODA_APP_TOKEN` is optional.
- The NYS PBF URL is configurable through `NYS_OSM_PBF_URL`.
- `CRAWL_FAST_PAGE_LIMIT=4` starts sitemap fallback after four unsuccessful high-signal pages.
- `CRAWL_SITEMAP_TIMEOUT_SECONDS=4`, `CRAWL_SITEMAP_MAX_DOCUMENTS=2`, and `CRAWL_SITEMAP_MAX_URLS=50` bound optional sitemap expansion; these limits do not reduce the normal page/depth limits.
- Generic Overpass, configured search API, and Common Crawl settings are optional; the full NYS workflow does not require paid search credentials.
- Multiple Compose worker replicas can process different domains in parallel. The PostgreSQL claim/active-domain rules serialize crawls per domain and `CRAWL_GLOBAL_CONCURRENCY` is a global ceiling. Increase workers gradually and measure host resources; do not speed up by removing robots, domain guards, or request delays.
