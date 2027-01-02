# Development and testing guide

## 1. Supported runtime

- Python: `>=3.12,<3.14` (Python 3.12 or 3.13).
- Production-style processing: Docker Compose, PostgreSQL 16, API container, one or more worker containers, and shared persistent storage.
- Unit-test fixtures use SQLite in memory. SQLite is not the production database and does not reproduce PostgreSQL-specific lock/concurrency behavior.
- PyOsmium requires the native runtime dependencies shipped in the Docker image. The Dockerfile installs `libexpat1`; rebuild the image after changing it.

Dependencies are pinned in both `pyproject.toml` and `requirements.txt`. Keep the two lists synchronized when dependencies change.

## 2. Set up a Python development environment (PowerShell)

From the repository root:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

If PowerShell blocks activation, use the current-user execution policy only if permitted on the machine, or invoke the environment interpreter directly:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
```

Do not put TOML configuration or Python source at the PowerShell prompt. Make edits in the named repository file.

## 3. Run the test suite

From the activated virtual environment:

```powershell
python -m pytest -q
```

Useful focused runs:

```powershell
python -m pytest tests/test_nys_data.py -q
python -m pytest tests/test_nys_source.py -q
python -m pytest tests/test_nys_ingestion.py -q
python -m pytest tests/test_nys_seed_endpoint.py -q
python -m pytest tests/test_crawler_policy.py -q
python -m pytest tests/test_email_export_dedup.py -q
python -m pytest tests/test_email_selection.py -q
python -m pytest tests/test_worker_discovery.py -q
python -m pytest tests/test_validation.py -q
```

These focused commands are examples for the NYS/crawler/export regression tests. Run the full suite before calling a change validated.

Automatic discovery changes should test these outcomes: supplied website/domain columns enqueue a crawl; strong unique NYS/OSM matches are accepted and queued; duplicate-name/city ties are skipped; weak candidates become `auto_skipped` instead of `pending`; and pre-existing pending candidates are processed by the worker's one-time resolution job.

Crawl-performance regression tests should also prove: a first-page MX-qualified email ends the site's crawl immediately; invalid/no-MX/suppressed candidates do not satisfy the stop condition; sitemaps are deferred until fast contact pages fail; an existing qualified, unsuppressed email suppresses repeat HTTP crawling; and Common Crawl is not called once a usable email is found. Keep these tests mocked—do not use external websites in CI.

Run lint when available:

```powershell
ruff check .
```

A configured mypy section exists in `pyproject.toml`, but do not describe type checking as a required passing gate until it has been run against the current branch and its existing findings have been assessed.

## 4. Docker-backed test and smoke-test sequence

The Docker image installs application and test requirements and copies the repository. After syncing a branch that changes application or Docker code, rebuild both API and worker images:

```powershell
docker compose up --build --scale worker=1 -d
docker compose ps
```

Check the API readiness response:

```powershell
Invoke-RestMethod http://localhost:8000/health
Invoke-RestMethod http://localhost:8000/api/system/status
```

Run the suite inside the API image:

```powershell
docker compose exec -T api python -m pytest -q
```

Check the worker's native OSM dependency:

```powershell
docker compose exec -T worker python -c "import ctypes, osmium; ctypes.CDLL('libexpat.so.1'); print('PyOsmium and Expat OK')"
```

Check the worker container and recent logs:

```powershell
docker compose ps
docker compose logs --since=10m worker
```

Expected readiness fields for the full Compose deployment include a reachable PostgreSQL database, persistent database, shared import storage, and a recent worker heartbeat. A worker heartbeat is time-sensitive; an old row is not evidence that a worker is currently alive.

## 5. Test layers and what they prove

| Layer | What it is useful for | What it does not prove |
|---|---|---|
| Pure/unit tests | Normalization, source parsing, match scoring, extraction, validation result mapping, route logic with test DB, idempotency and regressions. | Real external data coverage, network behavior, production data correctness. |
| SQLite-backed tests | Fast isolated model/business-logic tests. | PostgreSQL advisory locks, SKIP LOCKED behavior, real concurrent workers, production query plans. |
| Docker smoke test | Image builds, native libraries, Compose wiring, health endpoint, database connectivity, shared volume, live worker. | That OSM will match every firm or that firm websites publish email addresses. |
| Live-source run | Actual Socrata/Geofabrik downloads, PBF parsing, live matching, permitted crawling, CSV output. | Complete coverage or mailbox deliverability. |

The automated test suite should mock public network calls and use small fixtures. Do not make tests download the statewide PBF or perform a large live scrape.

## 6. Database schema changes

SQLAlchemy models live in `app/models.py`; Alembic is configured by `alembic.ini` and uses the `migrations/` directory.

For a schema change:

1. Update the model and related relationships/indexes/constraints.
2. Create a new Alembic revision; do not rewrite an already-applied migration.
3. Review the generated migration manually, especially nullable fields, uniqueness constraints, foreign keys, and backfill behavior.
4. Add tests for fresh schema creation and the affected query/write path.
5. Verify the migration against a disposable local database and, where feasible, PostgreSQL.
6. Never run an experimental migration against the operator's only database without a backup.

Do not use schema edits as a workaround for an application bug. Keep the migration and model definitions aligned.

## 7. Safe change process

Before implementation:
- Check `git status --short`, current branch, and `git log -1 --oneline`.
- Read the target module and its related tests.
- Check both open stacked PRs and the PR base/head relationship.
- Determine whether the change touches persistent data or worker queue semantics.

While implementing:
- Prefer small, isolated changes.
- Preserve batch checkpoints and idempotency.
- Preserve foreign-key/source provenance.
- Add regression tests for the original failure and the repaired behavior.
- Keep network calls mocked in unit tests.
- Avoid broad code formatting changes in compressed legacy files unless the task is explicitly a refactor.

Before reporting completion:
- Run the entire test suite and lint, or explicitly state which checks could not be run.
- For Docker changes, rebuild both API and worker and inspect health/logs.
- For pipeline changes, verify both job state and output data; do not infer success only from a green API response.
- Update documentation and provide the exact commit/branch and test results.
