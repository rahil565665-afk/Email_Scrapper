# AI development handover

**Last reviewed:** 2026-12-31  
**Repository:** `rahil565665-afk/Email_Scrapper`  
**Active feature branch:** `feature/nys-open-data-email-pipeline`

This is the handover entry point for a developer or AI agent taking over the project. It is a dated snapshot, not a substitute for checking the live repository, open PRs, or operator's local Docker state.

## 1. What the operator is trying to achieve

The goal is to create a practical system that starts without an existing website list and produces a CSV of publicly published law-firm business email addresses.

The New York-specific flow uses the official NYS Attorney Registrations dataset to obtain attorney/company/office records, groups attorneys into firm-office records, discovers candidate websites from public OSM lawyer-office data, crawls accepted sites, extracts displayed professional emails, and exports evidence-backed results.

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
- Do not guess domains or construct an email pattern from a person's name. Use only a candidate supported by source evidence and operator review/verification.
- Keep source lineage from raw row to office/attorney/domain/page/email observation.
- Crawl only verified domains, obey robots policy, validate redirect targets, block private/non-public destinations, and keep crawl limits.
- No SMTP mailbox probing. Syntax/DNS/MX are limited signals.
- Keep suppression filtering in export.
- Preserve idempotency, checkpointing, lease recovery, and resumable PBF downloads.
- Do not destroy local database or import-volume data during debugging.

## 4. Repository and pull-request context (checked 2026-12-31)

The GitHub repository default branch is `main`. The NYS pipeline changes are on the feature branch listed above.

At the time this document was added:
- PR #1, **Make local Docker deployment production-ready**, was open and unmerged, with head `fix/local-docker-production-readiness` and base `main`.
- PR #2, **Add automated New York attorney-to-email pipeline**, was open and unmerged, with head `feature/nys-open-data-email-pipeline` and base `fix/local-docker-production-readiness`.
- PR #2 was 50 commits ahead of its base and 0 commits behind in the repository comparison; GitHub reported it mergeable at that check.
- The PRs are stacked. Review/merge order and base changes matter. Do not merge either PR or retarget the base without the operator's instruction and a fresh check of both PRs.

For any new work, query GitHub for current branch heads/PR state before writing. This snapshot can become stale.

## 5. Latest known test/CI evidence

At the time of this handover:
- The latest feature-branch commit checked in the prior code audit had a Vercel status of `success`.
- No GitHub Actions workflow runs were returned for that commit for either push or pull-request events.
- A Vercel status is not a Python test result. It does not prove the API/worker can connect to PostgreSQL, read the shared volume, parse the statewide PBF, or produce email records.
- The operator had previously run 33 tests successfully on an earlier code state. That result predates the latest group of branch changes and must not be reported as the current branch's full-suite result.
- The current branch's complete test suite was not executed as part of the documentation handover.

Always record the exact command, commit, and result when running tests. Do not state "all tests pass" unless the current branch was actually tested.

## 6. Operator's last reported local data snapshot

This was reported during the 2026-12-31 conversation and may now be stale:

- 436,445 NYS attorney registration records had been imported.
- Those records were grouped into 79,333 NY firm/office records.
- The dashboard previously showed zero verified domains and zero discovered emails.
- Earlier worker logs showed a missing `libexpat.so.1` dependency and an interrupted Geofabrik PBF transfer. The Dockerfile was updated to install `libexpat1`, and the downloader was updated to resume partial downloads.
- Later dashboard state showed zero currently failed jobs and an idle worker, while the recent-error panel still contained historical errors.

Before taking action, inspect the live dashboard, `docker compose ps`, current worker logs, current job statuses, and source-import status. Do not automatically run the NYS collector again or delete the partial PBF. The stored firm/import data is valuable and the discovery stage may simply not have completed.

## 7. Important fixes already made on the feature branch

The following fixes are part of the documented development history and should not be reverted casually:

- Install the Expat runtime library needed by PyOsmium in the Docker image.
- Resume interrupted Geofabrik PBF downloads with byte-range validation and raw-byte streaming.
- Treat an ordinary missing `robots.txt` response as an empty policy while retaining restrictions for 401/403 and transient failures.
- Leave close/ambiguous OSM firm matches for manual review rather than auto-accepting the top match.
- Link NYS attorney rows to their exact `SourceRecord` provenance rows.
- Reuse an already-created domain when approving a duplicate candidate instead of violating the firm/domain uniqueness constraint.
- Emit OSM enrichment counters that distinguish mapped offices, website coverage, email tags, matches, accepted domains, and review candidates.

The branch also includes tests for these regression areas. Run the full suite before concluding that the current branch is healthy.

## 8. Known gaps and risks to keep visible

1. **Source coverage is incomplete.** NYS has no website/email fields and OSM does not map every office. Zero emails can be a coverage problem rather than a dashboard/export bug.
2. **Attorney status filtering is not implemented in the NYS office filter.** The status field is preserved, but current inclusion logic is company-name + New York state. Decide explicitly whether inactive records should remain in the dataset before changing this behavior.
3. **OSM email tags are diagnostic-only in the enrichment path.** Seeing a source email tag in the metrics does not mean it is stored/exported. A future change should preserve OSM source attribution.
4. **Live end-to-end processing is not proven by a Vercel build.** It needs real PostgreSQL, shared storage, a live worker, internet access to NYS/Geofabrik, and permitted target websites.
5. **SQLite tests do not validate PostgreSQL locking/concurrency.** Add or run PostgreSQL integration coverage for worker claims, leases, idempotency, and migrations.
6. **Email checks are not mailbox verification.** No SMTP probing is performed.
7. **Existing legacy modules use compressed formatting.** Avoid broad reformatting mixed into functional fixes; do focused cleanups with tests.

## 9. Recommended next actions for the next developer/AI

1. Check branch/working-tree state and fetch the current feature branch. Do not overwrite local uncommitted changes.
2. Run the full test suite on the exact feature-branch head and record failures/results.
3. Rebuild API and worker images and verify Docker Compose health, PostgreSQL, shared storage, and current worker heartbeat.
4. Inspect the operator's existing NYS source import and job state before triggering any collection action.
5. Resume the existing enrichment/download where appropriate; preserve the partial PBF.
6. Read the enrichment metrics. Review uncertain website matches. Confirm accepted-domain crawl jobs actually complete.
7. Verify that the database contains email observations and that CSV export contains data before declaring success.
8. Add PostgreSQL integration tests and decide the inactive-attorney / OSM-email-tag product behavior as explicit issues, not assumptions.
9. Keep this handover, the architecture map, operations runbook, and history up to date whenever a material behavior or deployment decision changes.

## 10. Reporting standard

When handing work back to the operator, state separately:
- code reviewed/changed;
- tests actually run and their exact results;
- Docker/API/worker checks actually run;
- live pipeline stages actually completed;
- whether any email rows were verified to exist;
- whether the CSV was checked for real records;
- remaining uncertainties and limitations.

Never convert "code exists" into "it works end-to-end" without evidence.
