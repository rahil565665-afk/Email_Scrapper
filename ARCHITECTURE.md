# Architecture and operational design

## Components
- FastAPI control plane and browser dashboard.
- PostgreSQL persistence and durable job queue.
- Independently scalable worker containers for file imports, domain discovery, and crawling.
- Shared /data/imports volume for uploaded source files.
- SQLAlchemy models and Alembic initial migration.

## Pipeline
1. A streamed multipart upload is saved to the shared import volume and its import job is inserted into PostgreSQL.
2. Import workers parse CSV or JSON/JSONL in bounded batches, normalize fields, persist source provenance, link attorney records, and enqueue discovery or crawl jobs.
3. Explicitly supplied websites are treated as supplied provenance. Other domains come from optional OpenStreetMap Overpass or an administrator-configured JSON search API. No search-engine result pages are scraped and no domain is guessed from a firm name.
4. Domain candidates receive name, location, address, phone, and identity-evidence scores. Automatic acceptance requires a score of at least 85 plus corroborating information. Lower-confidence candidates remain in manual review.
5. Crawl workers only accept domains marked verified. They read robots.txt, observe per-domain delay, limit page count/depth/body size/redirects, remain within the verified registrable domain, and stop on access blocks. No proxies, stealth, CAPTCHA bypass, authentication bypass, or mailbox SMTP probing are used.
6. Each discovered email is normalized and stored globally once; each page creates a source observation containing the exact URL and extraction evidence. Syntax, DNS and MX states are independent.
7. Unsuppressed contact observations can be reviewed and exported as streamed CSV.

## Durable queue
The crawl_jobs table is a PostgreSQL-backed work queue. Claiming is performed in a short transaction using SELECT ... FOR UPDATE SKIP LOCKED. Jobs store their owner, attempt count, lease expiry, retry time, and terminal status. A heartbeat thread renews active leases. Expired leases become retryable. PostgreSQL advisory locking protects the configured global crawl-slot limit. Imports persist a row-number checkpoint with every committed batch, so restarts skip previously committed rows.

Each domain's URL queue is persisted separately. Completed pages are not enqueued again on restart; interrupted URLs remain eligible. The unique job and URL keys prevent duplicate queue entries.

## Scale and operating assumptions
Imports are streamed from disk and processed in configurable batches (default 500). The schema is indexed for identity matching, job claiming, domain review, and email filtering. Deploy additional worker replicas against the same PostgreSQL instance and shared import volume. Throughput depends on database and VPS capacity; do not treat a 100,000-row target as a time guarantee. Run the supplied synthetic benchmark on the intended 4-vCPU/8-GB PostgreSQL host before choosing worker count.

The current importer favors conservative correctness and source-row preservation. For very large datasets, measure query throughput on PostgreSQL and consider adding COPY/staging-table based ingestion once the real input schema and dedup policy are stable.

## Data model
firms, attorneys, source_records, source_imports, domains, domain_candidates, crawl_jobs, crawl_urls, crawled_pages, emails, email_observations, suppression_entries, audit_events, error_logs, pipeline_state, and worker_heartbeats.

## Providers and compliance
User CSV/JSON and properly licensed state-bar exports are the primary bulk inputs. OpenStreetMap Overpass and configured JSON search endpoints are optional and disabled by default. COMMON_CRAWL_INDEX_URL is reserved for supplementary URL-index enrichment and must point to a specific current collection index; it is not a primary firm source or an archived email-content source. Commercial use of external datasets must be checked against the source licence and terms.

Only publicly displayed professional business contact information is collected. Public display is not blanket permission for marketing. Review CAN-SPAM and other applicable requirements; suppression entries are always excluded from outreach exports. An MX record does not prove mailbox existence or deliverability.


## Supported local production deployment

The full data plane is deployed with Docker Compose. The API, PostgreSQL, and each crawler worker use the same Compose project. Both the API and worker mount the named `app-data` volume at `/data`; uploaded files are written to `/data/imports`, and the source-import row stores that shared path. PostgreSQL uses the separate persistent `postgres-data` volume.

Compose sets `IMPORT_STORAGE_SHARED=true` only for services using the shared named volume. The API readiness endpoint verifies a live PostgreSQL connection, the PostgreSQL dialect, the shared-storage setting/directory, and a worker heartbeat newer than 120 seconds before it reports that imports are available. The upload endpoint independently enforces the same readiness contract, so callers cannot bypass the dashboard's disabled controls.

The API health check deliberately does not require a worker heartbeat: the worker container depends on API health before it starts, so checking for a worker in that health check would create a startup deadlock. Worker availability is reported separately by `/api/system/status`.

The Vercel deployment is dashboard/API-function hosting only. It is not a full processing deployment because function storage is ephemeral and the platform does not run the continuously polling Docker worker. The runtime status therefore never reports imports as available inside Vercel.

The API port in Compose binds to loopback (`127.0.0.1`) by default. For a Linux VPS, put a TLS reverse proxy in front of that loopback listener; do not publish PostgreSQL or the worker service.

## Crawl network safety

Crawler HTTP requests disable ambient proxy configuration and install a request hook that validates every request/redirect before it is sent. Targets must remain on the verified registrable domain, use HTTP/HTTPS on standard web ports, and resolve only to globally routable IP addresses. This blocks direct access to loopback, RFC1918/private, link-local, reserved, and IP-literal destinations. DNS rebinding defenses are best-effort at request time; deploy behind an outbound firewall that also denies private/link-local address ranges for defense in depth.
