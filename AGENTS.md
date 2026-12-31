# Repository instructions for contributors and AI coding agents

Read these files before changing application behavior:

1. [README.md](README.md) — product scope, deployment, and operator overview.
2. [AI handover](docs/AI_HANDOFF.md) — project goals, branch context, current known state, and open risks.
3. [Architecture](docs/ARCHITECTURE.md) — service topology, data model, job lifecycle, and module responsibilities.
4. [Development guide](docs/DEVELOPMENT.md) — environment, tests, migrations, and change workflow.
5. [Operations runbook](docs/OPERATIONS_RUNBOOK.md) — safe local operation and recovery.
6. [Data sources and responsible use](docs/DATA_SOURCES_AND_COMPLIANCE.md) — data provenance, source boundaries, and crawler policy.
7. [Development history](docs/PROJECT_HISTORY.md) — milestone-level history and pull-request structure.

## Product contract

This project imports law-firm and attorney-office records, discovers candidate official websites, crawls only accepted/verified websites, extracts publicly displayed professional business email addresses, records evidence and validation status, and exports unsuppressed results.

The New York workflow starts from the public NYS Attorney Registrations dataset and matches its office records against OpenStreetMap (OSM) lawyer-office objects. The NYS dataset does not contain websites or email addresses. OSM is incomplete. Never promise complete coverage or invent a missing website or email.

## Non-negotiable engineering invariants

- The full processing deployment is Docker Compose with PostgreSQL, the FastAPI API/dashboard, at least one long-running worker, and the same persistent `/data` volume mounted by API and workers.
- The API alone is not the processing system. Do not remove the worker or shared volume and then claim imports/crawls are supported.
- Vercel is a dashboard/API control-plane deployment only. It does not replace the persistent worker + shared file volume needed for the full NYS import and crawl pipeline.
- Preserve source provenance. Do not break the relationships between `SourceImport`, `SourceRecord`, `Firm`, `Attorney`, `Domain`, `CrawledPage`, `Email`, and `EmailObservation`.
- Crawl only explicitly supplied websites or candidates automatically accepted by the evidence rules. There must be no required manual domain-approval step. Weak or ambiguous matches must be marked `auto_skipped` with a reason, not guessed or put into a blocking review queue. Preserve same-site redirect checks, public-IP/SSRF checks, robots handling, crawl limits, request delays, and retry policy.
- Do not add SMTP mailbox probing. Syntax, DNS, and MX checks are not mailbox verification.
- Preserve suppression behavior: suppressed addresses must not appear in CSV exports.
- Keep NYS downloads paginated and bounded. Keep OSM PBF processing streaming and its download resumable. Preserve the one-time worker job that resolves legacy pending candidates after upgrades.
- Do not commit secrets, real `.env` values, personal access tokens, passwords, database dumps, or private contact exports.

## Protect operator data

The local database and Docker named volumes may contain a large import and review history. Treat them as valuable user data.

- Never run `docker compose down -v`, `docker volume rm`, destructive SQL, `DROP TABLE`, a destructive migration, or a database reset against an operator environment unless the user explicitly asks and a backup plan is agreed.
- Never overwrite `.env` or change its secrets as part of a routine code fix.
- Before advising a fresh NYS import, inspect the existing import/job state. Do not start a duplicate collector merely because the email count is still zero.
- Preserve `*.part` OSM download files when retrying; the downloader is designed to resume them.
- A historical error-log entry is not necessarily a currently failed job. Compare current job status, worker heartbeat, and timestamps.
- Do not treat a blank CSV as success: the export route can return headers even when there are zero email records.

## Development workflow

1. Check the current branch, working tree, open PRs, and latest remote commit before editing.
2. Read the target module and its tests before changing it.
3. Make the smallest safe change; avoid unrelated formatting churn in legacy modules.
4. Add or update tests for behavior changes, including failure/retry and duplicate/idempotency cases where relevant.
5. Run `python -m pytest -q`. Use PostgreSQL integration tests for PostgreSQL locking/concurrency behavior; SQLite unit fixtures do not prove those semantics.
6. Run `ruff check .` when available.
7. For Docker/runtime changes, rebuild both API and worker images and verify health plus a live worker heartbeat.
8. Update the relevant documentation and this handover if architecture, configuration, operations, or known limitations change.
9. Report exactly which commands were run and their results. Never claim tests passed if they were not executed.

## Branch and deployment discipline

The New York pipeline work is maintained on `feature/nys-open-data-email-pipeline`. It is a stacked pull request whose base is `fix/local-docker-production-readiness`; inspect both PRs before changing their base or merging. Do not merge, deploy to production, or change hosting architecture unless the user asks.

Use PowerShell-compatible commands in operator instructions where possible. Do not ask the user to paste secrets into chat.
