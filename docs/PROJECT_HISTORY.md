# Project development history

This is a milestone summary, not a replacement for Git commit history. The commit graph is the source of truth for exact ordering, authorship, and diffs.

## Main project milestones

The following initial implementation commits are visible in the repository history:

| Commit | Milestone |
|---|---|
| [4fcc009](https://github.com/rahil565665-afk/Email_Scrapper/commit/4fcc0091918f0bb75eeb5b4568efcef9cbaf3fcc) | Initialize the law-firm email discovery project. |
| [dc61b19](https://github.com/rahil565665-afk/Email_Scrapper/commit/dc61b19b07c82b00b2ce5eb70bf27cb168aef3c4) | Implement the core firm/business-email discovery pipeline. |
| [935e8ec](https://github.com/rahil565665-afk/Email_Scrapper/commit/935e8ec36d5abfc96909dc5da31c5c6af992a879) | Complete operator controls and expand worker-recovery tests. |
| [5bb6c45](https://github.com/rahil565665-afk/Email_Scrapper/commit/5bb6c45a1fd4e0a2948c713b734590f0dcde2855) | Harden crawl evidence updates and dashboard metrics. |
| [a7fc810](https://github.com/rahil565665-afk/Email_Scrapper/commit/a7fc810a019b9270ae1a07e3b3bd7a6517cdb4ae) | Add a Vercel serverless deployment and password-protected dashboard. |
| [0611812](https://github.com/rahil565665-afk/Email_Scrapper/commit/06118126dba57c67c808d7118ab61a7f55ab8792) | Declare FastAPI runtime dependencies for Vercel. |
| [15841d6](https://github.com/rahil565665-afk/Email_Scrapper/commit/15841d6beb507b15a7de13fa16234fe681787cca) | Bundle the protected dashboard with the Vercel FastAPI function. |

## New York public-data pipeline work

The NYS pipeline is maintained in the stacked branch `feature/nys-open-data-email-pipeline`. Significant changes during this development cycle include:

- Detect the official NYS registration CSV by its expected header and canonicalize its attorney/company/office fields.
- Download the Socrata dataset in bounded, ordered 50,000-row pages and retain source provenance.
- Group attorneys by firm-office identity rather than treating each attorney registration as a distinct firm.
- Add the Geofabrik statewide PBF download and a streaming PyOsmium scan for OSM lawyer-office objects.
- Add resumable PBF transfers, byte-range checks, raw-byte streaming, retry behavior, and the Expat runtime dependency.
- Match OSM firm names and available city/address/phone/ZIP evidence to NYS firms; automatically accept only strong unique matches and mark weak/ambiguous candidates `auto_skipped`.
- Record enrichment counters so a zero-domain outcome can be diagnosed by stage rather than inferred from a single dashboard total.
- Preserve exact SourceRecord linkage for imported attorneys.
- Make manual candidate approval idempotent when the domain already exists.
- Correct missing-`robots.txt` handling while retaining 401/403 restrictions and transient failure behavior.
- Add regression tests around OSM download resume, robots behavior, automatic firm matching, source provenance, legacy pending-candidate resolution, uploaded domain columns, and export deduplication.
- Change the dashboard from required manual domain approval to unattended domain decisions; display skipped candidates for diagnostics only.
- Perform focused unused-import cleanups after the code audit.

To inspect the authoritative sequence and all individual changes:

```powershell
git log --oneline --decorate --graph --all
git log --oneline -- app/
git log --oneline -- tests/
```

The repository's Git history contains the full commit-level record. This document intentionally summarizes the engineering milestones rather than copying every one-line commit title.

## Crawl-speed and one-contact optimization (2027-01-02)

The email-crawl path was changed to reduce time-to-first-qualified-contact while retaining syntax, DNS, explicit MX, robots, same-site, SSRF, and request-delay checks. The crawler checks contact/team pages before optional sitemap discovery, stops after one qualifying address, skips repeat crawls for websites that already have an unsuppressed qualified contact, and defers Common Crawl until ordinary URLs are exhausted. It records stage timings and worker queue wait/runtime. Queue serialization now uses the registrable website so separate firm rows mapped to the same site cannot be crawled concurrently. Sitemap fallback has bounded timeout/document/URL limits. Regression tests cover early stop, deferred fallbacks, existing-result fast paths, deterministic URL priority, and shared-website queue locking.

## Pull-request structure

At the time of this document update (2026-12-31), the work is organized as two open, unmerged PRs:

- PR #1: [Make local Docker deployment production-ready](https://github.com/rahil565665-afk/Email_Scrapper/pull/1), from `fix/local-docker-production-readiness` into `main`.
- PR #2: [Add automated New York attorney-to-email pipeline](https://github.com/rahil565665-afk/Email_Scrapper/pull/2), from `feature/nys-open-data-email-pipeline` into `fix/local-docker-production-readiness`.

PR #2 is stacked on PR #1. Keep that relationship in mind when reviewing the diff: comparing PR #2 to `main` includes the base PR's work as well as the NYS feature. Do not silently retarget or merge a stacked PR.

The default branch and feature branches may not contain identical deployment/configuration files. Always inspect the checked-out branch and compare it with its PR base before applying changes.

## Deployment clarification

The Vercel work adds a protected dashboard/API deployment path. It does not make the long-running worker, PostgreSQL persistence, and shared source-file volume available as a complete Vercel serverless pipeline. The supported full processing deployment remains Docker Compose (or infrastructure with equivalent persistent database, shared storage, and worker capabilities).
