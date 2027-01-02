# Local operations runbook

This runbook is for the full Docker Compose deployment on Windows/Docker Desktop or a Linux host. Use the repository root as the working directory.

## 1. Before starting

Confirm Docker Desktop is running and that the repository's `.env` has been configured from `.env.example`. Production settings require separate strong values for the admin token, dashboard password, dashboard session secret, and PostgreSQL password. The crawler user-agent must contain a monitored operator email address.

Never paste these secrets into support chats or commit the real `.env`.

## 2. Start or update the stack without deleting data

```powershell
docker compose up --build --scale worker=1 -d
docker compose ps
```

This rebuilds API and worker from the current source and starts the database. It does not intentionally delete named volumes.

Open the dashboard at [http://localhost:8000](http://localhost:8000) and sign in with `DASHBOARD_PASSWORD`.

Check health:

```powershell
Invoke-RestMethod http://localhost:8000/health
Invoke-RestMethod http://localhost:8000/api/system/status
```

For a full processing deployment, confirm:
- PostgreSQL is healthy and the API reports a PostgreSQL engine.
- Shared persistent import storage is available.
- At least one worker is currently connected.
- The dashboard is not paused or stopped.

## 3. Start the New York public-data workflow once

The dashboard action **Collect public New York law-office data** calls `POST /api/sources/new-york`.

It queues the official NYS attorney-registration download. The worker then:
1. downloads the Socrata CSV in 50,000-row pages;
2. imports and groups named New York office records;
3. preserves attorney/source-record provenance;
4. downloads the New York Geofabrik OSM PBF;
5. streams lawyer-office objects through PyOsmium;
6. matches firms to office websites;
7. automatically accepts strong, unique matches and queues their crawls; weak or ambiguous matches are recorded as `auto_skipped` with an explanation.

The endpoint refuses a new run when it detects an active NYS import or its key jobs. It does not mean that a second collector run is always useful. Before starting another run, inspect the existing source import and jobs in the dashboard. If the firms are already imported, do not click the collector again just because the email count is zero.

No paid API credential is required for the core NYS/Socrata + Geofabrik OSM workflow. The optional Socrata app token can be left empty. A network connection to those public sources and to firm websites is still required.

## 4. Monitor the pipeline

Each registrable website has a hard cumulative cap of `CRAWL_MAX_PAGE_REQUESTS_PER_SITE` page requests (default 8), shared across continuation jobs and duplicate firm records for the same site. The cap prevents deep news/blog and practice-area archives from generating dozens of repeated crawl batches. Once reached, remaining URLs are marked skipped and no further continuation or Common Crawl fallback is scheduled for that site. Public PDFs remain eligible when discovered through a contact/profile path and are bounded by `CRAWL_PDF_MAX_PAGES` (default 25).

### Fast path and latency diagnostics

The crawler checks the homepage and a short list of common contact paths first. It does not fetch a sitemap before that first pass. Sitemap fallback starts after four unsuccessful page requests, is capped at 4 seconds per document and 2 documents, and only keeps up to 8 contact/about/attorney/team/office/firm-profile URLs. Internal links are ranked: contact/email first, then about/firm/office pages, then team directories, with individual attorney biographies deliberately lower. Existing queued URLs are also re-ranked, so older uniform priorities do not put bios ahead of contact pages. As soon as one address passes syntax, DNS resolution, and explicit MX validation, it saves the page evidence and stops crawling that website. Websites with an existing unsuppressed qualifying email are skipped on later refreshes without making HTTP requests. The refresh sweep excludes those domains before reopening completed URL rows; the crawler also closes any stale queued URL rows on its existing-email fast path. The worker never schedules a continuation when a qualifying email was found or already existed. For an already-qualified site, a healthy log entry should show `pages=0`, `already_had_verified_email=True`, and `continuation_queued=False`. Optional Common Crawl URL-index lookup is deferred until the ordinary crawl found no qualifying address and all normal queued pages for that site have been processed.

A page-level timeout, request/DNS failure, or HTTP 5xx is now recorded against that URL and the worker continues to other queued same-site pages instead of retrying the entire firm crawl. HTTP 429 and robots-level failures still use the retry path. The configured `CRAWL_REQUEST_DELAY_SECONDS` is still respected between robots retrieval and the first page request, between subsequent page requests, and between sitemap documents. Robots rules, same-site/SSRF checks, response limits, and DNS/MX requirements are unchanged. Static image/media, stylesheet, script, and font URLs are excluded from the crawl queue (including stale queued assets from earlier runs). The same parsed HTML tree is reused for contact extraction and link discovery, avoiding an unnecessary second HTML parse per page.

Each completed crawl job now logs timing fields: `robots_seconds`, `sitemap_seconds`, `page_fetch_seconds`, `email_validation_seconds`, `duration_seconds`, `page_requests`, plus `queue_wait` and `run_time` at the worker level. Use the component that is actually high to locate the bottleneck:
- High `queue_wait`: the worker is busy with other websites; consider a second worker.
- High `page_fetch_seconds`: the target site's network/server response is slow.
- High `robots_seconds`: the site is slow or not responding to its robots request; crawling cannot safely skip this check.
- High `sitemap_seconds`: fallback sitemap requests are slow; the new bounded limits cap this stage.
- High `email_validation_seconds`: DNS/MX is slow; do not weaken the positive-MX requirement to hide it.

To view recent job timing records in PowerShell:

```powershell
docker compose logs --since=30m worker | Select-String "Completed job"
```

### Increase throughput across different websites

Each worker process handles one job at a time. Multiple worker replicas are already supported by Docker Compose; no separate crawler service or second database is required. Start with four workers on a machine with adequate memory and CPU:

```powershell
docker compose up -d --scale worker=4 worker
docker compose ps
docker stats --no-stream
```

The `CRAWL_GLOBAL_CONCURRENCY` setting is the database-enforced ceiling for simultaneously running crawl jobs (default 10). Four workers can run up to four crawl jobs concurrently; raising the ceiling above the worker count does not create more workers. The PostgreSQL queue permits different websites to run in parallel, while only one active crawl per registrable website is allowed—even when multiple firm records point to that same site. This improves total list throughput; it does not send parallel requests to the same firm's site.

On a local laptop, keep four workers initially and check Task Manager or `docker stats --no-stream` for CPU and memory pressure. Increase to six only if the machine remains responsive, memory is not near its limit, and containers are not restarting. The current global ceiling of 10 supports that setting. Reduce the replica count if Docker Desktop becomes sluggish or the database/worker containers restart.

To return to two workers:

```powershell
docker compose up -d --scale worker=2 worker
```

A target of 3,000 new verified website contacts per day means averaging 125 per hour. Worker count alone cannot guarantee that: the result depends on how many verified firm websites are available, the fraction that publicly publish an extractable email, network latency, and site restrictions. Measure the actual yield after scaling rather than treating crawled websites as discovered emails.

Check the number of distinct registrable websites that received a newly observed MX-qualified address in the last 24 hours:

```powershell
docker compose exec -T db psql -U scraper -d scraper -c "SELECT COUNT(DISTINCT d.registrable_domain) AS websites_with_new_verified_email FROM email_observations eo JOIN emails e ON e.id=eo.email_id JOIN domains d ON d.id=eo.domain_id WHERE eo.first_seen >= NOW() - INTERVAL '24 hours' AND e.syntax_status='valid' AND e.dns_status='resolved' AND e.mx_status='mx_found';"
```

Compare that figure with completed crawl jobs over the same period to understand the actual email yield. A page crawl that finds no public address is still a completed crawl, not an error.

Follow current worker logs:

```powershell
docker compose logs --since=10m -f worker
```

Follow API logs separately:

```powershell
docker compose logs --since=10m -f api
```

Useful dashboard counters include firms, verified domains, auto-skipped sites, crawled domains, emails, jobs by status, and failed jobs.

The NYS OSM enrichment completion log includes counters such as:
- `osm_law_offices`
- `offices_with_website`
- `offices_without_website`
- `offices_with_email_tag`
- `offices_without_firm_match`
- `matched`
- `domains_accepted`
- `domains_already_present`
- `auto_skipped_ambiguous`
- `auto_skipped_low_confidence`
- `non_firm_websites_skipped`

Interpret the stages separately:
- Firms imported but zero domains: enrichment has not completed, no candidate office websites were found, or matching did not accept any domain.
- Domains accepted but zero emails: crawl jobs still need to run, sites may be inaccessible, or pages may not publish an email.
- Auto-skipped candidates: these did not meet the initial matching rules. A separate worker job pages through all saved OSM candidates in bounded batches, inspects up to three robots-allowed homepage/contact pages, and promotes a candidate only when page identity and location evidence support the association. Transient timeouts, DNS failures, HTTP 429, and server errors are retried in delayed follow-up passes (up to three inspections); permanent blocks and inconclusive identity matches remain skipped. No manual approval is required.
- Emails found: inspect source-page evidence and validation status before exporting.

An OSM `email` tag is included in enrichment diagnostics; it is still not stored as an email result. Website crawling extracts from mailto links, JSON-LD, visible text, Cloudflare-protected addresses, selected contact/accessibility attributes, source markup, common textual obfuscations, and bounded public PDF text. No extractor can guarantee an address where a site does not publish one, blocks access, or only renders the contact value dynamically in the browser.

## 5. Automatic website decisions

No domain-approval action is required. The system automatically accepts only supported matches:

- An exact normalized firm name plus a unique NYS office in the matching city can be accepted automatically.
- When a name is duplicated, address, phone, ZIP, and a clear score margin must identify one winner.
- Fuzzy matches need near-exact name similarity, matching city, an independent location signal, and a clear score margin.
- Social-network profiles and common lawyer-directory pages are excluded as firm-owned websites.

Weak or ambiguous candidates are saved as `auto_skipped` with an explanation. They are not crawled and do not block the processing of other firms. The dashboard's skipped-sites panel is informational only.

A one-time worker job resolves pending candidates created by older releases: strong, unique exact-name/city OSM matches are promoted and queued for crawling; the rest are automatically skipped. This reuses the existing database records and does not require downloading the OSM PBF again.

A website listed in OSM is a public map contribution, not a guarantee that it is current, official, or controlled by the firm.

## 6. Export the email list

When the email counter is non-zero, use the dashboard export action or open:

```text
http://localhost:8000/api/export.csv
```

The endpoint streams CSV data, removes suppressed contacts, and returns **at most one selected email address per registrable website**. The selector requires valid syntax, resolved DNS, and an explicit MX record. When several qualified addresses are published, it prefers general business contacts, then client-intake contacts, then other categories, using extraction confidence and source method as tie-breakers. Alternative published addresses may remain in the private observation ledger as source evidence, but they are not emitted as separate website results.

If the CSV contains only a header, the export route may be functioning correctly while the database still has zero discovered email records. Check the dashboard's email count and recent worker logs. Do not interpret a blank CSV as proof that the statewide import produced emails.

The validation fields describe syntax and DNS/MX evidence. They do not prove mailbox existence or message deliverability.

## 7. Recovery and troubleshooting

### Worker fails to import PyOsmium because Expat is missing

The Dockerfile installs `libexpat1`. Rebuild the worker and API images from the repository:

```powershell
docker compose up --build --scale worker=1 -d
docker compose exec -T worker python -c "import ctypes, osmium; ctypes.CDLL('libexpat.so.1'); print('PyOsmium and Expat OK')"
```

### OSM download was interrupted

The OSM downloader preserves a partial `*.osm.pbf.part` file and resumes with an HTTP byte-range request after checking the server's `Content-Range`. Do not delete the partial file as a first troubleshooting step.

Inspect recent worker logs:

```powershell
docker compose logs --since=30m worker
```

If repeated attempts fail, check available disk space, network stability, and whether the remote server honors range requests. The downloader validates content length/ranges and caps the file size; do not remove those safeguards to force a download.

### Worker appears idle

A running worker may be idle because there is no eligible job or because the pipeline is paused/stopped. Check:
- `docker compose ps` for a running worker container;
- the current pipeline mode in the dashboard;
- job counts/status;
- the latest worker heartbeat time;
- the most recent worker logs.

Old heartbeat rows are historical. Use their timestamps, not merely their presence.

### Dashboard shows old errors but zero failed jobs

The error log is historical and can retain earlier failures after recovery. Compare it with the current job-status counts. A historical log entry does not necessarily mean a job is currently failed.

### Zero verified domains

Confirm the NYS import completed and the OSM enrichment job actually ran. Review the enrichment metrics, especially `offices_with_website`, `matched`, `domains_accepted`, and the automatic skip counters. OSM does not map every law firm and the pipeline intentionally avoids inventing websites. Weak matches are skipped automatically instead of being sent for approval.

### Zero emails after domains are accepted

Confirm crawl jobs were queued and completed. Check robots policy, network/website errors, page/depth limits, and whether the website displays business email addresses. A phone number or contact form alone will not become an email record.

### Shared import storage is unavailable

The API and worker must mount the same Compose named volume at `/data`, with `IMPORT_DIR=/data/imports` and `IMPORT_STORAGE_SHARED=true` in their effective Compose environment. Do not set the shared flag true when API and worker are actually on separate ephemeral filesystems.

## 8. Safe stop, backup, and restore discipline

Stop containers while preserving data:

```powershell
docker compose down
```

**Do not use `docker compose down -v` for routine shutdowns.** The `-v` option removes named volumes, including PostgreSQL data and shared import files.

Create a PostgreSQL logical backup:

```powershell
docker compose exec -T db pg_dump -U scraper scraper | Set-Content -Encoding ascii .\law-firm-discovery-backup.sql
```

The SQL dump does not include files in `app-data`. Back up the shared import volume separately if original source files and resumable downloads must be retained. Test restoration to a separate disposable database/volume before relying on a backup.

## 9. Useful API endpoints

| Endpoint | Purpose |
|---|---|
| `GET /health` | Basic readiness response. |
| `GET /api/system/status` | API, database, storage, worker, and runtime mode. |
| `GET /api/stats` | Import/firm/domain/email/job counters. |
| `POST /api/sources/new-york` | Queue NYS public-data collection. |
| `POST /api/pipeline/{start,resume,pause,stop}` | Change global pipeline mode. |
| `POST /api/jobs/retry-failed` | Retry currently failed jobs. |
| `GET /api/domain-candidates?status=auto_skipped` | Inspect candidates automatically skipped for insufficient or ambiguous evidence. |
| `POST /api/domain-candidates/{id}/review` | Legacy/manual override endpoint retained for compatibility; not required in the automatic workflow. |
| `GET /api/emails` | Browse discovered email results. |
| `GET /api/export.csv` | Stream unsuppressed CSV results. |
| `GET /api/workers` | Inspect worker heartbeats. |
| `GET /api/errors` | Inspect historical error records. |

Management endpoints require an authenticated dashboard session or `X-Admin-Token`. Do not expose the local API or PostgreSQL port to an untrusted network.
