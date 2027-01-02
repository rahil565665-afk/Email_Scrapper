# AI development handover

**Last reviewed:** 2027-01-02  
**Repository:** `rahil565665-afk/Email_Scrapper`  
**Active feature branch:** `feature/nys-open-data-email-pipeline`

This is the handover entry point for a developer or AI agent taking over the project. It is a dated snapshot, not a substitute for checking the live repository, open PRs, or operator's local Docker state.

## 1. What the operator is trying to achieve

The goal is an unattended system that starts from a firm/office list and produces a CSV of publicly published law-firm business email addresses. A website/domain column in an upload is crawled automatically. For the New York public-data workflow, NYS attorney-office records are matched to OSM office websites and strong unique matches are automatically crawled without operator approval.

The New York-specific flow uses the official NYS Attorney Registrations dataset to obtain attorney/company/office records, groups attorneys into firm-office records, discovers candidate websites from public OSM lawyer-office data, automatically accepts only strong unique matches, crawls those sites, extracts displayed professional emails, and exports evidence-backed results. Weak and ambiguous candidates are marked `auto_skipped`; they do not wait for a person to approve them.

The operator expects a dashboard to control the workflow and wants the project to be maintainable by another AI without having to rediscover the design decisions and current limitations from chat history.

## 2. How to understand the project quickly

Read in this order:

1. `README.md`
2. `AGENTS.md`
3. `docs/ARCHITECTURE.md`
4. `docs/OPERATIONS_RUNBOOK.md`
5. `docs/DEVELOPMENT.md`
6. `docs/DATA_SOURCES_AND_COMPLIANCE.md`
7. `docs/PROJECT_HISTORY.md`

Then inspect:
- `app/main.py` for routes/auth/dashboard integration;
- `app/ingestion.py` for batching/idempotency/provenance;
- `app/nys_source.py` and `app/nys_data.py` for the NYS/OSM-specific pipeline;
- `app/worker.py` and `app/jobs.py` for job dispatch and recovery;
- `app/crawler.py`, `app/extraction.py`, and `app/validation.py` for the crawl-to-email path;
- `app/models.py` and `migrations/` for persistent data structures;
- related tests under `tests/`.

## 3. Architecture decisions that must remain clear

- Full processing runs under Docker Compose: PostgreSQL + FastAPI API/dashboard + long-running worker + a shared persistent import volume.
- The API enqueues work; the worker performs downloads, imports, enrichment, and crawls.
- Vercel is a dashboard/API control-plane option only. It is not the complete persistent worker deployment.
- NYS registrations contain no website or email column. OSM is a separate, incomplete data source. A successful firm import is not a successful website match or email discovery run.
- Do not guess domains or construct an email pattern from a person's name. Automatically accept only matches that meet the evidence rules; mark weak/ambiguous matches `auto_skipped` with a reason. Do not make manual domain approval a prerequisite for progress.
- Keep source lineage from raw row to office/attorney/domain/page/email observation.
- Crawl only explicitly supplied websites or automatically accepted domains, obey robots policy, validate redirect targets, block private/non-public destinations, and keep crawl limits.
- No SMTP mailbox probing. Syntax/DNS/MX are limited signals.
- Keep suppression filtering in export.
- Preserve idempotency, checkpointing, lease recovery, and resumable PBF downloads.
- Do not destroy local database or import-volume data during debugging.

## 4. Repository and pull-request context (checked 2026-12-31)

The GitHub repository default branch is `main`. The NYS pipeline changes are on the feature branch listed above.

At the time this document was added:
- PR #1, **Make local Docker deployment production-ready**, was open and unmerged, with head `fix/local-docker-production-readiness` and base `main`.
- PR #2, **Add automated New York attorney-to-email pipeline**, was open and unmerged, with head `feature/nys-open-data-email-pipeline` and base `fix/local-docker-production-readiness`.
- PR #2 is stacked on PR #1. Commit counts and mergeability are time-sensitive; query both PRs and the current branch before merging.
- The PRs are stacked. Review/merge order and base changes matter. Do not merge either PR or retarget the base without the operator's instruction and a fresh check of both PRs.

For any new work, query GitHub for current branch heads/PR state before writing. This snapshot can become stale.

## 5. Latest known test/CI evidence

Latest automated verification:
- The operator ran `docker compose exec -T api python -m pytest -q` on commit `3d57a14`; **39 passed in 2.97s**, and confirmed `PyOsmium and Expat OK`, API health, PostgreSQL, shared storage, and a live worker heartbeat.
- After the unattended-domain changes, GitHub Actions ran `python -m pytest -q` on commit `305d1c7`; **49 passed in 0.88s** (workflow run `52999954863`). This covers all repository unit tests on Python 3.12, including the new automatic-resolution tests.
- That CI run is not a Docker/PostgreSQL concurrency test and does not prove a live NYS crawl has produced emails. The operator still needs to rebuild their local API/worker images and observe the existing pending-candidate resolution and crawl jobs.
- The latest Vercel check was reported as a build-rate-limit failure; Vercel is not the processing data plane and that result is separate from the passing Python test run.

Always record the exact command, commit, and result when running tests. Do not state "all tests pass" unless the current branch was actually tested.

## 6. Operator's last reported local data snapshot

This was reported during the 2026-12-31 conversation and may now be stale:

- 436,445 NYS attorney registration records had been imported.
- Those records were grouped into 79,333 NY firm/office records.
- The OSM enrichment run completed with 735 lawyer-office objects scanned, 96 matches, zero automatically accepted domains under the old conservative threshold, and 109 candidates awaiting review. The new code queues a one-time database-only worker job to resolve those legacy candidates without another PBF download.
- The user then rebuilt the worker with `libexpat1`; the PyOsmium import check passed and the 478.4 MB OSM PBF was scanned successfully.
- The API reported PostgreSQL healthy, shared persistent storage available, imports supported, and a live worker. The operator subsequently ran the 39-test suite noted above.
- The current code adds automatic matching and a one-time worker sweep for the 109 legacy pending candidates; these results have not yet been observed on the local database.

Before taking action, inspect the live dashboard, `docker compose ps`, current worker logs, current job statuses, and source-import status. Do not automatically run the NYS collector again or delete the partial PBF. The stored firm/import data is valuable and the discovery stage may simply not have completed.

## 7. Important fixes already made on the feature branch

The following fixes are part of the documented development history and should not be reverted casually:

- Install the Expat runtime library needed by PyOsmium in the Docker image.
- Resume interrupted Geofabrik PBF downloads with byte-range validation and raw-byte streaming.
- Treat an ordinary missing `robots.txt` response as an empty policy while retaining restrictions for 401/403 and transient failures.
- Automatically accept strong, unique exact-name/city matches; if names are duplicated, require a clear corroborating address/phone/ZIP match and score margin. Fuzzy matches require near-exact similarity plus city and secondary location evidence. Mark ambiguous/weak candidates `auto_skipped`.
- Link NYS attorney rows to their exact `SourceRecord` provenance rows.
- Reuse already-created firm domains, flush newly enqueued jobs/candidates so repeated operations within one transaction see them, and avoid unique-constraint errors or duplicate crawl jobs.
- Emit OSM enrichment counters that distinguish mapped offices, website coverage, email tags, matches, accepted domains, ambiguous skips, low-confidence skips, and non-firm websites.

The branch also includes tests for these regression areas. Run the full suite before concluding that the current branch is healthy.

- Crawl jobs now queue a separate continuation job when the URL queue still contains eligible same-domain URLs after the page limit; this prevents workers from becoming idle after eight pages while sitemap URLs remain.

## 8. Crawl-performance work (2027-01-02)

The feature branch now uses a fast-first, one-verified-contact-per-site crawl path:

- The conventional contact/team paths are seeded before sitemap discovery. Sitemaps are deferred until the initial page pass fails to yield an MX-qualified address and are bounded by a per-document timeout, document count, and URL count.
- Extracted candidates on a page are sorted by contact category/confidence/source method. The crawler stores the first address that passes syntax, resolved DNS, and explicit MX checks, then closes remaining queued URLs for that site. It does not weaken email validation or add SMTP probing.
- A prior unsuppressed valid/resolved/MX-found observation satisfies the site requirement and prevents repeat HTTP crawling during future refresh jobs.
- The configured request delay is preserved before the first page request (after robots retrieval), between subsequent page requests, and between sitemap documents. No parallel requests are issued to a single website.
- Optional Common Crawl seeding is performed only when the ordinary crawl did not find a verified address.
- Worker and crawler logs include queue wait, total runtime, request count, robots/sitemap/page-fetch/DNS-validation timings. Use these to distinguish backlog from slow target sites or DNS.
- Multiple worker replicas can process different sites concurrently, while queue logic serializes by registrable website (including separate firm records that point to the same domain). Increase replicas gradually after measuring host resources.
- Common Crawl URL-index enrichment is deferred until the ordinary crawl has no verified address and no ordinary queued pages remain; this avoids delaying contact-page results or sitemap/internal-page work.

New settings in `app/config.py` / `.env.example`: `CRAWL_FAST_PAGE_LIMIT=4`, `CRAWL_SITEMAP_TIMEOUT_SECONDS=4`, `CRAWL_SITEMAP_MAX_DOCUMENTS=2`, and `CRAWL_SITEMAP_MAX_URLS=50`. Existing `.env` files can omit them and use these code defaults.

The intended result is one *domain-mail-routing-qualified* contact per website, not proof that the individual mailbox exists. MX checks are not SMTP mailbox verification. Sites with no published email, slow responses, blocked pages, or slow DNS can still take longer; do not remove robots, SSRF, same-site, timeout, or request-delay protections to force them through.

## 9. Known gaps and risks to keep visible

1. **Source coverage is incomplete.** NYS has no website/email fields and OSM does not map every office. A list with no website column also needs a configured discovery source; no source means there is nothing reliable to crawl. Zero emails can be a coverage problem rather than a dashboard/export bug.
2. **Attorney status filtering is not implemented in the NYS office filter.** The status field is preserved, but current inclusion logic is company-name + New York state. Decide explicitly whether inactive records should remain in the dataset before changing this behavior.
3. **OSM email tags are diagnostic-only in the enrichment path.** Seeing a source email tag in the metrics does not mean it is stored/exported. A future change should preserve OSM source attribution.
4. **Live end-to-end processing is not proven by a Vercel build.** It needs real PostgreSQL, shared storage, a live worker, internet access to NYS/Geofabrik, and permitted target websites.
5. **SQLite tests do not validate PostgreSQL locking/concurrency.** Add or run PostgreSQL integration coverage for worker claims, leases, idempotency, and migrations.
6. **Email checks are not mailbox verification.** No SMTP probing is performed.
7. **Existing legacy modules use compressed formatting.** Avoid broad reformatting mixed into functional fixes; do focused cleanups with tests.
8. **No manual approval is required.** The dashboard shows auto-skipped candidates as read-only diagnostics. The legacy review API route is retained for compatibility, but the automatic pipeline must not create new pending candidates.

## 10. Recommended next actions for the next developer/AI

1. Check branch/working-tree state and fetch the current feature branch. Do not overwrite local uncommitted changes.
2. Run the full test suite on the exact feature-branch head and record failures/results.
3. Rebuild API and worker images and verify Docker Compose health, PostgreSQL, shared storage, and current worker heartbeat.
4. Inspect the operator's existing NYS source import and job state before triggering any collection action.
5. Resume the existing enrichment/download where appropriate; preserve the partial PBF.
6. Read the enrichment metrics. Confirm strong matches were automatically accepted, weak/ambiguous matches were auto-skipped, and accepted-domain crawl jobs actually complete.
7. Verify that the database contains email observations and that CSV export contains data before declaring success.
8. Add PostgreSQL integration tests and decide the inactive-attorney / OSM-email-tag product behavior as explicit issues, not assumptions. Keep `pending` reserved for old rows or explicit legacy/manual operations; new weak matches must use `auto_skipped`.
9. Keep this handover, the architecture map, operations runbook, and history up to date whenever a material behavior or deployment decision changes.

## 11. Reporting standard

When handing work back to the operator, state separately:
- code reviewed/changed;
- tests actually run and their exact results;
- Docker/API/worker checks actually run;
- live pipeline stages actually completed;
- whether any email rows were verified to exist;
- whether the CSV was checked for real records;
- remaining uncertainties and limitations.

Never convert "code exists" into "it works end-to-end" without evidence.
