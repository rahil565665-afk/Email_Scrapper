"""Download and enrich NYS attorney registrations using the public NY OSM extract."""
from __future__ import annotations

import csv
import io
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

import httpx
from rapidfuzz import fuzz, process
from sqlalchemy import select

from app.config import settings
from app.discovery import is_eligible_website_url, score_domain_candidate
from app.models import Domain, DomainCandidate, Firm, SourceImport, utcnow
from app.normalize import (
    normalize_address,
    normalize_name,
    normalize_phone,
    normalize_state,
    normalize_url,
    normalize_zip,
    registrable_domain,
)
from app.nys_data import (
    NYS_OSM_ATTRIBUTION_URL,
    NYS_OSM_PBF_URL,
    NYS_SODA_URL,
    extract_osm_law_office,
)

log = logging.getLogger("email_scrapper.nys_source")
PAGE_SIZE = 50_000
MAX_NYS_ROWS = 1_000_000
MAX_OSM_BYTES = 2 * 1024 * 1024 * 1024
MAX_SKIPPED_WEBSITE_RECHECK_ATTEMPTS = 5
WEBSITE_IDENTITY_CHECK_VERSION = 2

def _is_eligible_firm_website(url: str | None) -> bool:
    """Use the shared policy for public firm websites, not profiles/directories."""
    return is_eligible_website_url(url)


def _user_agent() -> str:
    return settings.crawl_user_agent


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After", "")
    try:
        return max(1.0, min(float(value), 120.0))
    except (TypeError, ValueError):
        return 5.0


def download_nys_registration_csv(destination: str | Path) -> dict[str, int]:
    """Download the official Socrata CSV in bounded pages and atomically publish it."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    partial.unlink(missing_ok=True)
    headers = {"User-Agent": _user_agent(), "Accept": "text/csv"}
    if settings.nys_soda_app_token:
        headers["X-App-Token"] = settings.nys_soda_app_token

    normalized_header: list[str] | None = None
    total_rows = 0
    pages = 0
    timeout = httpx.Timeout(120.0, connect=20.0)

    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
            with partial.open("w", encoding="utf-8", newline="") as output:
                writer = csv.writer(output)
                offset = 0
                while True:
                    response: httpx.Response | None = None
                    for attempt in range(5):
                        try:
                            response = client.get(
                                NYS_SODA_URL,
                                params={
                                    "$limit": PAGE_SIZE,
                                    "$offset": offset,
                                    "$order": "registration_number",
                                },
                            )
                            if response.status_code == 429 or response.status_code >= 500:
                                delay = _retry_after(response)
                                if attempt == 4:
                                    response.raise_for_status()
                                time.sleep(delay)
                                continue
                            response.raise_for_status()
                            break
                        except httpx.HTTPError:
                            if attempt == 4:
                                raise
                            time.sleep(min(2 ** attempt, 20))
                    if response is None:
                        raise RuntimeError("New York Open Data returned no response.")

                    reader = csv.reader(io.StringIO(response.text))
                    header = next(reader, None)
                    if not header:
                        if offset == 0:
                            raise RuntimeError("The New York dataset returned an empty CSV.")
                        break

                    page_header = [
                        str(value).strip().lstrip("\ufeff").casefold().replace(" ", "_")
                        for value in header
                    ]
                    required = {
                        "registration_number",
                        "first_name",
                        "last_name",
                        "company_name",
                        "city",
                        "state",
                    }
                    missing = required.difference(page_header)
                    if missing:
                        raise RuntimeError(
                            "The NYS dataset schema changed; missing expected columns: "
                            + ", ".join(sorted(missing))
                        )
                    if normalized_header is None:
                        normalized_header = page_header
                        writer.writerow(header)
                    elif normalized_header != page_header:
                        raise RuntimeError("NYS CSV columns changed between download pages.")

                    page_rows = 0
                    for row in reader:
                        if not row:
                            continue
                        writer.writerow(row)
                        page_rows += 1
                    output.flush()
                    pages += 1
                    total_rows += page_rows
                    log.info(
                        "Downloaded NYS attorney registration page %s: %s rows (total %s)",
                        pages,
                        page_rows,
                        total_rows,
                    )
                    if total_rows > MAX_NYS_ROWS:
                        raise RuntimeError("NYS download exceeded the configured safety row limit.")
                    if page_rows < PAGE_SIZE:
                        break
                    offset += page_rows

        if total_rows == 0 or normalized_header is None:
            raise RuntimeError("The official NYS dataset contained no attorney registration rows.")
        os.replace(partial, destination)
        return {"rows": total_rows, "pages": pages}
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def queue_nys_registration_import(db, import_id: int) -> dict[str, int]:
    """Download the official NYS dataset, then enqueue its normal resumable import job."""
    from app.ingestion import enqueue

    source_import = db.get(SourceImport, import_id)
    if source_import is None:
        raise ValueError(f"NYS source import {import_id} does not exist.")
    try:
        result = download_nys_registration_csv(source_import.file_path)
        source_import.status = "queued"
        source_import.error_message = None
        db.commit()
        enqueue(
            db,
            f"import:{source_import.id}",
            "import",
            source_import_id=source_import.id,
            priority=70,
        )
        db.commit()
        return result
    except Exception as exc:
        db.rollback()
        source_import = db.get(SourceImport, import_id)
        if source_import is not None:
            source_import.status = "failed"
            source_import.error_message = str(exc)[:2000]
            db.commit()
        raise


def _parse_content_range(value: str | None, expected_start: int) -> int:
    """Validate a byte Content-Range header and return the complete object size."""
    import re

    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", (value or "").strip())
    if not match:
        raise ValueError(f"Invalid or missing HTTP Content-Range: {value!r}")
    start, end, total = (int(part) for part in match.groups())
    if start != expected_start or end < start or total <= end:
        raise ValueError(
            f"Unexpected HTTP Content-Range {value!r}; expected it to start at byte {expected_start}."
        )
    return total


OSM_DOWNLOAD_MAX_ATTEMPTS = 8
OSM_DOWNLOAD_RETRY_BASE_SECONDS = 5
MIN_OSM_BYTES = 1_000_000


def download_nys_osm_pbf(destination: str | Path) -> Path:
    """Download the New York OSM PBF, resuming an interrupted HTTP Range download."""
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and destination.stat().st_size > MIN_OSM_BYTES:
        return destination

    partial = destination.with_name(destination.name + ".part")
    timeout = httpx.Timeout(120.0, connect=30.0, read=300.0)
    base_headers = {
        "User-Agent": _user_agent(),
        "Accept": "application/octet-stream",
        # Range offsets and Content-Length must refer to the exact bytes written.
        "Accept-Encoding": "identity",
    }
    url = settings.nys_osm_pbf_url or NYS_OSM_PBF_URL

    with httpx.Client(timeout=timeout, follow_redirects=True, headers=base_headers) as client:
        for attempt in range(OSM_DOWNLOAD_MAX_ATTEMPTS):
            offset = partial.stat().st_size if partial.exists() else 0
            if offset > MAX_OSM_BYTES:
                partial.unlink(missing_ok=True)
                raise RuntimeError("Partial New York OSM extract exceeded the 2 GB safety limit.")

            request_headers = {"Range": f"bytes={offset}-"} if offset else {}
            if offset:
                log.info(
                    "Resuming New York OSM PBF download at %.1f MB (attempt %s/%s)",
                    offset / (1024 * 1024),
                    attempt + 1,
                    OSM_DOWNLOAD_MAX_ATTEMPTS,
                )
            else:
                log.info(
                    "Starting New York OSM PBF download (attempt %s/%s)",
                    attempt + 1,
                    OSM_DOWNLOAD_MAX_ATTEMPTS,
                )

            try:
                with client.stream("GET", url, headers=request_headers) as response:
                    if response.status_code == 429 or response.status_code >= 500:
                        response.raise_for_status()
                    response.raise_for_status()

                    if response.status_code == 206:
                        expected_total = _parse_content_range(
                            response.headers.get("Content-Range"), offset
                        )
                        append = offset > 0
                        mode = "ab" if append else "wb"
                    elif response.status_code == 200:
                        # Some mirrors ignore Range. A full 200 response must replace,
                        # never append to, the partial file.
                        if offset:
                            log.warning(
                                "OSM server did not honor Range; restarting the file from byte zero."
                            )
                        expected_total = int(response.headers["Content-Length"]) if response.headers.get("Content-Length") else None
                        mode = "wb"
                    else:
                        raise RuntimeError(
                            f"Unexpected OSM download HTTP status: {response.status_code}"
                        )

                    size = offset if mode == "ab" else 0
                    with partial.open(mode) as output:
                        for chunk in response.iter_raw():
                            size += len(chunk)
                            if size > MAX_OSM_BYTES:
                                partial.unlink(missing_ok=True)
                                raise RuntimeError(
                                    "New York OSM extract exceeded the 2 GB safety limit."
                                )
                            output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())

                actual_size = partial.stat().st_size
                if expected_total is not None and actual_size != expected_total:
                    raise httpx.RemoteProtocolError(
                        f"Incomplete OSM download: received {actual_size} of {expected_total} bytes."
                    )
                if actual_size < MIN_OSM_BYTES:
                    raise RuntimeError(
                        "The downloaded New York OSM extract is unexpectedly small."
                    )

                os.replace(partial, destination)
                log.info(
                    "Downloaded New York OSM PBF: %.1f MB",
                    actual_size / (1024 * 1024),
                )
                return destination

            except httpx.HTTPStatusError as exc:
                retryable_status = (
                    exc.response.status_code == 429 or exc.response.status_code >= 500
                )
                if not retryable_status or attempt + 1 >= OSM_DOWNLOAD_MAX_ATTEMPTS:
                    raise
                delay = _retry_after(exc.response)
                log.warning(
                    "OSM server returned HTTP %s; retrying in %.1f seconds.",
                    exc.response.status_code,
                    delay,
                )
                time.sleep(delay)
            except httpx.TransportError as exc:
                if attempt + 1 >= OSM_DOWNLOAD_MAX_ATTEMPTS:
                    log.exception(
                        "OSM download failed after %s attempts; keeping the partial file for a later retry.",
                        OSM_DOWNLOAD_MAX_ATTEMPTS,
                    )
                    raise
                delay = min(OSM_DOWNLOAD_RETRY_BASE_SECONDS * (2 ** attempt), 60)
                saved_size = partial.stat().st_size if partial.exists() else 0
                log.warning(
                    "OSM download interrupted (%s). Keeping %.1f MB and retrying in %s seconds.",
                    exc,
                    saved_size / (1024 * 1024),
                    delay,
                )
                time.sleep(delay)

    raise RuntimeError("OSM download ended without producing a complete file.")

def scan_osm_law_offices(pbf_path: str | Path, callback: Callable[[dict[str, Any]], None]) -> int:
    """Stream office=lawyer objects from a PBF without loading the extract into memory."""
    try:
        import osmium
    except ImportError as exc:
        raise RuntimeError(
            "OSM enrichment needs PyOsmium. Rebuild the Docker image with "
            "the pinned 'osmium' dependency from requirements.txt."
        ) from exc

    class LawyerOfficeHandler(osmium.SimpleHandler):
        def __init__(self, on_record: Callable[[dict[str, Any]], None]):
            super().__init__()
            self.on_record = on_record
            self.count = 0

        def _handle(self, obj: Any, element_type: str) -> None:
            tags = {tag.k: tag.v for tag in obj.tags}
            record = extract_osm_law_office(tags, element_type, obj.id)
            if record:
                self.count += 1
                self.on_record(record)

        def node(self, obj: Any) -> None:
            self._handle(obj, "node")

        def way(self, obj: Any) -> None:
            self._handle(obj, "way")

        def relation(self, obj: Any) -> None:
            self._handle(obj, "relation")

    handler = LawyerOfficeHandler(callback)
    handler.apply_file(str(pbf_path), locations=False)
    return handler.count


def _load_ny_firm_index(db) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    by_name: dict[str, list[dict[str, Any]]] = {}
    by_city: dict[str, list[dict[str, Any]]] = {}
    statement = (
        select(
            Firm.id,
            Firm.name,
            Firm.normalized_name,
            Firm.city,
            Firm.state,
            Firm.address,
            Firm.phone,
            Firm.zip_code,
        )
        .where(Firm.state == "NY")
    )
    result = db.execute(statement.execution_options(stream_results=True)).yield_per(2000)
    for row in result:
        item = {
            "id": row.id,
            "name": row.name,
            "normalized_name": row.normalized_name or normalize_name(row.name),
            "city": row.city,
            "state": row.state,
            "address": row.address,
            "phone": row.phone,
            "zip_code": row.zip_code,
        }
        name_key = normalize_name(item["name"])
        city_key = normalize_name(item["city"])
        if name_key:
            by_name.setdefault(name_key, []).append(item)
        if city_key:
            by_city.setdefault(city_key, []).append(item)
    return by_name, by_city


def _has_strong_osm_identity(
    office: dict[str, Any],
    match: dict[str, Any],
    ranked: list[dict[str, Any]],
    by_name: dict[str, list[dict[str, Any]]],
) -> tuple[bool, str | None]:
    """Decide whether one OSM website can be crawled without operator review.

    Exact firm name plus a unique office in the same city is sufficient. When a
    firm name is duplicated within a city, address/phone/ZIP evidence must identify
    one winner. Fuzzy names need near-exact similarity, matching city, a second
    independent location signal, and a clear score margin.
    """
    firm = match["firm"]
    evidence = match["score"]["evidence"]
    name_key = normalize_name(office.get("name"))
    firm_key = normalize_name(firm.get("name"))
    exact_name = bool(name_key and name_key == firm_key)
    exact_name_matches = by_name.get(name_key, []) if name_key else []
    city_key = normalize_name(office.get("city"))
    same_city = [
        item for item in exact_name_matches
        if city_key and normalize_name(item.get("city")) == city_key
    ]

    if exact_name and city_key and len(same_city) == 1 and same_city[0]["id"] == firm["id"]:
        return True, None

    strong_location = (
        bool(evidence.get("phone_match"))
        or float(evidence.get("address_score") or 0) >= 18
        or bool(evidence.get("zip_match"))
    )
    if exact_name and len(exact_name_matches) == 1 and strong_location:
        return True, None

    if exact_name and len(same_city) > 1 and strong_location:
        top_margin = (
            ranked[0]["score"]["score"] - ranked[1]["score"]["score"]
            if len(ranked) > 1 else 100
        )
        if ranked and ranked[0]["firm"]["id"] == firm["id"] and top_margin >= 12:
            return True, None

    name_similarity = float(evidence.get("name_similarity_percent") or 0)
    city_match = bool(evidence.get("city_match"))
    if not exact_name and name_similarity >= 97 and city_match and strong_location:
        top_margin = (
            ranked[0]["score"]["score"] - ranked[1]["score"]["score"]
            if len(ranked) > 1 else 100
        )
        if ranked and ranked[0]["firm"]["id"] == firm["id"] and top_margin >= 12:
            return True, None

    if len(ranked) > 1 and ranked[0]["score"]["score"] - ranked[1]["score"]["score"] < 8:
        return False, "ambiguous_top_matches"
    return False, "insufficient_identity_evidence"


def _rank_firm_matches(
    office: dict[str, Any],
    by_name: dict[str, list[dict[str, Any]]],
    by_city: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    name_key = normalize_name(office.get("name"))
    if not name_key or not _is_eligible_firm_website(office.get("website")):
        return []

    exact = by_name.get(name_key, [])
    pool = exact
    city_key = normalize_name(office.get("city"))
    if not pool and city_key:
        city_firms = by_city.get(city_key, [])
        if city_firms:
            choices = [item["normalized_name"] for item in city_firms]
            hits = process.extract(
                name_key,
                choices,
                scorer=fuzz.token_set_ratio,
                limit=5,
                score_cutoff=80,
            )
            pool = [city_firms[index] for _match, _score, index in hits]

    ranked: list[dict[str, Any]] = []
    for firm in pool:
        score = score_domain_candidate(
            firm,
            {
                "name": office.get("name"),
                "city": office.get("city"),
                "state": office.get("state") or "NY",
                "address": office.get("address"),
                "phone": office.get("phone"),
                "zip_code": office.get("zip_code"),
                "website": office.get("website"),
            },
        )
        if score and score["score"] >= 50:
            ranked.append({"firm": firm, "score": score})
    ranked.sort(key=lambda item: item["score"]["score"], reverse=True)

    for item in ranked:
        accepted, reason = _has_strong_osm_identity(office, item, ranked, by_name)
        item["score"]["auto_accept"] = accepted
        item["score"]["auto_skip_reason"] = reason

    if len(ranked) > 1 and ranked[0]["score"]["score"] - ranked[1]["score"]["score"] < 8:
        # A near-tie is ambiguous. Do not accept either office-to-firm association.
        for item in ranked[:2]:
            item["score"]["auto_accept"] = False
            item["score"]["auto_skip_reason"] = "ambiguous_top_matches"
    return ranked[:2]


def _save_osm_match(db, office: dict[str, Any], match: dict[str, Any]) -> str:
    from app.ingestion import enqueue

    firm = match["firm"]
    score = match["score"]
    website = normalize_url(score["url"])
    if not website or not _is_eligible_firm_website(website):
        return "ignored"
    domain_name = registrable_domain(website)
    evidence = {
        **score["evidence"],
        "osm_element_url": office["osm_url"],
        "osm_element_type": office["osm_element_type"],
        "osm_element_id": office["osm_element_id"],
        "source_dataset": "Geofabrik New York OpenStreetMap extract",
        "source_url": NYS_OSM_ATTRIBUTION_URL,
    }

    candidate = db.scalar(
        select(DomainCandidate).where(
            DomainCandidate.firm_id == firm["id"],
            DomainCandidate.candidate_url == website,
        )
    )
    if candidate is not None and candidate.review_status == "rejected":
        # Preserve an explicit prior operator rejection.
        return "ignored_rejected"

    existing_domain = db.scalar(
        select(Domain).where(
            Domain.firm_id == firm["id"],
            Domain.registrable_domain == domain_name,
        )
    )
    if existing_domain:
        enqueue(
            db,
            f"crawl:{existing_domain.id}",
            "crawl",
            firm_id=firm["id"],
            domain_id=existing_domain.id,
            priority=80,
        )
        if candidate is not None:
            candidate.review_status = "accepted"
            candidate.reviewed_at = utcnow()
            candidate.evidence = {**(candidate.evidence or {}), **evidence, "automatic_decision": "reused_existing_domain"}
        return "existing"

    if score.get("auto_accept"):
        domain = Domain(
            firm_id=firm["id"],
            domain=domain_name,
            registrable_domain=domain_name,
            website_url=website,
            discovery_source="openstreetmap_geofabrik_ny",
            confidence_score=score["score"],
            verification_status="verified",
            verification_evidence=evidence,
        )
        db.add(domain)
        db.flush()
        if candidate is not None:
            candidate.review_status = "accepted"
            candidate.reviewed_at = utcnow()
            candidate.evidence = {**(candidate.evidence or {}), **evidence, "automatic_decision": "accepted"}
        enqueue(
            db,
            f"crawl:{domain.id}",
            "crawl",
            firm_id=firm["id"],
            domain_id=domain.id,
            priority=80,
        )
        return "accepted"

    skip_reason = score.get("auto_skip_reason") or "insufficient_identity_evidence"
    skipped_evidence = {**evidence, "automatic_decision": "auto_skipped", "automatic_decision_reason": skip_reason}
    if candidate is None:
        db.add(
            DomainCandidate(
                firm_id=firm["id"],
                candidate_url=website,
                source="openstreetmap_geofabrik_ny",
                confidence_score=score["score"],
                evidence=skipped_evidence,
                review_status="auto_skipped",
                reviewed_at=utcnow(),
            )
        )
    else:
        candidate.confidence_score = max(candidate.confidence_score, score["score"])
        candidate.evidence = skipped_evidence
        candidate.review_status = "auto_skipped"
        candidate.reviewed_at = utcnow()
    # Make the candidate visible to later matches in this transaction; the
    # worker's SessionLocal factory disables autoflush.
    db.flush()
    return "auto_skipped_ambiguous" if skip_reason == "ambiguous_top_matches" else "auto_skipped_low_confidence"


def _legacy_candidate_is_safe_to_accept(db, candidate: DomainCandidate, firm: Firm, name_city_cache: dict[tuple[str, str], int]) -> bool:
    """Conservatively auto-approve strong pending OSM matches from older runs."""
    evidence = candidate.evidence or {}
    if candidate.source != "openstreetmap_geofabrik_ny":
        return False
    if not evidence.get("osm_element_id") or not evidence.get("osm_element_type"):
        return False
    if not evidence.get("city_match") or float(evidence.get("name_similarity") or 0) < 39.5:
        return False
    if not _is_eligible_firm_website(candidate.candidate_url):
        return False

    name_key = firm.normalized_name or normalize_name(firm.name)
    city_key = normalize_name(firm.city)
    cache_key = (name_key, city_key)
    if cache_key not in name_city_cache:
        same_name_rows = db.scalars(
            select(Firm).where(Firm.normalized_name == name_key, Firm.state == "NY")
        ).all()
        name_city_cache[cache_key] = sum(
            1 for item in same_name_rows if normalize_name(item.city) == city_key
        )
    return name_city_cache[cache_key] == 1


def auto_resolve_legacy_pending_candidates(db, batch_size: int = 250) -> dict[str, int]:
    """Resolve old pending candidates without requiring manual action.

    High-confidence, unique exact-name/city OSM matches are accepted and crawled.
    Other legacy candidates are marked auto_skipped with an explanation; they do
    not hold the import pipeline open for operator review.
    """
    from app.ingestion import enqueue

    totals = {"accepted": 0, "reused": 0, "auto_skipped": 0}
    name_city_cache: dict[tuple[str, str], int] = {}

    while True:
        candidates = db.scalars(
            select(DomainCandidate)
            .where(DomainCandidate.review_status == "pending")
            .order_by(DomainCandidate.id)
            .limit(batch_size)
        ).all()
        if not candidates:
            break

        for candidate in candidates:
            firm = db.get(Firm, candidate.firm_id)
            url = normalize_url(candidate.candidate_url)
            can_accept = bool(firm and url and _legacy_candidate_is_safe_to_accept(
                db, candidate, firm, name_city_cache
            ))
            if can_accept and firm is not None and url is not None:
                domain_name = registrable_domain(url)
                domain = db.scalar(
                    select(Domain).where(
                        Domain.firm_id == firm.id,
                        Domain.registrable_domain == domain_name,
                    )
                )
                if domain is None:
                    domain = Domain(
                        firm_id=firm.id,
                        domain=domain_name,
                        registrable_domain=domain_name,
                        website_url=url,
                        discovery_source=candidate.source,
                        confidence_score=candidate.confidence_score,
                        verification_status="verified",
                        verification_evidence=candidate.evidence or {},
                    )
                    db.add(domain)
                    db.flush()
                    totals["accepted"] += 1
                else:
                    totals["reused"] += 1

                enqueue(
                    db,
                    f"crawl:{domain.id}",
                    "crawl",
                    firm_id=firm.id,
                    domain_id=domain.id,
                    priority=80,
                )
                candidate.review_status = "accepted"
                candidate.evidence = {
                    **(candidate.evidence or {}),
                    "automatic_decision": "accepted_legacy_unique_exact_name_city",
                }
            else:
                candidate.review_status = "auto_skipped"
                candidate.evidence = {
                    **(candidate.evidence or {}),
                    "automatic_decision": "auto_skipped",
                    "automatic_decision_reason": "legacy_match_did_not_meet_automatic_confidence_rules",
                }
                totals["auto_skipped"] += 1
            candidate.reviewed_at = utcnow()

        db.commit()

    log.info("Legacy pending domain candidates automatically resolved: %s", totals)
    return totals



def _candidate_site_identity(
    firm: Firm,
    candidate: DomainCandidate,
    site: dict[str, Any],
    duplicate_name_city: bool = False,
) -> dict[str, Any]:
    """Require visible site identity plus independent office-location evidence."""
    firm_name = normalize_name(firm.name)
    if len(firm_name) < 8 or len(firm_name.split()) < 2:
        return {"accepted": False, "reason": "firm_name_too_generic"}

    title = str(site.get("title") or "")
    headings = [str(item) for item in site.get("headings") or []]
    description = str(site.get("description") or "")
    body = str(site.get("text") or "")
    header_values = [title, description, *headings]
    header_scores = [
        fuzz.token_set_ratio(firm_name, normalize_name(value))
        for value in header_values
        if normalize_name(value)
    ]
    header_score = max(header_scores, default=0)
    body_normalized = normalize_name(body)
    body_phrase_match = bool(body_normalized and firm_name in body_normalized)

    city = normalize_name(firm.city)
    city_match_on_page = bool(city and len(city) >= 4 and city in body_normalized)
    body_digits = re.sub(r"\D", "", body)
    firm_phone = normalize_phone(firm.phone)
    phone_match_on_page = bool(firm_phone and firm_phone in body_digits)
    firm_zip = normalize_zip(firm.zip_code)
    zip_match_on_page = bool(firm_zip and firm_zip in body_digits)
    address = normalize_address(firm.address)
    address_match_on_page = bool(
        address
        and len(address) >= 10
        and fuzz.partial_ratio(address, normalize_address(body) or "") >= 90
    )
    page_location_signal = phone_match_on_page or zip_match_on_page or address_match_on_page

    old_evidence = candidate.evidence or {}
    osm_location_signal = bool(
        old_evidence.get("phone_match")
        or old_evidence.get("zip_match")
        or float(old_evidence.get("address_score") or 0) >= 18
    )
    osm_city_match = bool(old_evidence.get("city_match"))
    prior_location_signal = osm_city_match and osm_location_signal
    strong_heading = header_score >= 92

    # A domain containing a distinctive firm-name token is useful corroboration,
    # but it is never sufficient by itself to accept a website.
    domain_label = registrable_domain(candidate.candidate_url).split(".", 1)[0].casefold()
    generic_name_tokens = {
        "about", "and", "associates", "at", "attorney", "attorneys", "firm",
        "group", "law", "legal", "office", "offices", "of", "the",
    }
    # Do not treat city/state words in a firm name as distinctive brand tokens.
    generic_name_tokens.update(normalize_name(firm.city).split())
    generic_name_tokens.update(normalize_name(firm.state).split())
    distinctive_name_tokens = [
        token for token in firm_name.split()
        if len(token) >= 4 and token not in generic_name_tokens
    ]
    domain_name_tokens = [
        token for token in distinctive_name_tokens
        if token in domain_label
    ]
    domain_name_match = bool(domain_name_tokens)

    # Identically named firms in one city need page-level location corroboration.
    if duplicate_name_city and not page_location_signal:
        return {
            "accepted": False,
            "reason": "duplicate_firm_name_requires_page_level_location_match",
            "header_score": round(header_score, 2),
            "city_match_on_page": city_match_on_page,
            "domain_name_match": domain_name_match,
            "domain_name_tokens": domain_name_tokens,
        }

    supported_location = city_match_on_page or page_location_signal or (
        prior_location_signal and candidate.confidence_score >= 65
    )
    strong_brand_and_page_location = (
        domain_name_match and city_match_on_page and page_location_signal
    )
    strong_brand_with_osm_location = (
        domain_name_match
        and city_match_on_page
        and prior_location_signal
        and header_score >= 80
    )
    exact_brand_and_osm_identity = (
        domain_name_match
        and strong_heading
        and body_phrase_match
        and prior_location_signal
        and candidate.confidence_score >= 55
    )

    accepted = (
        (strong_heading and supported_location)
        or (body_phrase_match and (page_location_signal or (city_match_on_page and prior_location_signal)))
        or strong_brand_and_page_location
        or strong_brand_with_osm_location
        or exact_brand_and_osm_identity
    )
    return {
        "accepted": bool(accepted),
        "reason": "website_content_identity_confirmed" if accepted else "website_content_identity_not_confirmed",
        "header_score": round(header_score, 2),
        "body_phrase_match": body_phrase_match,
        "city_match_on_page": city_match_on_page,
        "phone_match_on_page": phone_match_on_page,
        "zip_match_on_page": zip_match_on_page,
        "address_match_on_page": address_match_on_page,
        "domain_name_match": domain_name_match,
        "domain_name_tokens": domain_name_tokens,
        "pages_inspected": int(site.get("pages") or 0),
        "title": title[:300],
    }

def recheck_skipped_website_candidates(
    db,
    limit: int | None = None,
    batch_size: int = 100,
) -> dict[str, int]:
    """Content-check every saved auto-skipped OSM site using bounded keyset batches.

    Temporary network, DNS, rate-limit and server failures remain retryable for
    up to three inspections. Permanent blocks and inconclusive identity matches
    are checkpointed so later sweeps do not repeatedly hit the same site.
    """
    from app.crawler import inspect_candidate_website
    from app.ingestion import enqueue

    totals = {
        "checked": 0,
        "accepted": 0,
        "rejected_or_uncertain": 0,
        "unreachable": 0,
        "retryable": 0,
    }
    duplicate_cache: dict[tuple[str, str], bool] = {}
    last_id = 0
    processed = 0
    max_candidates = None if limit is None else max(1, min(int(limit), 5000))
    batch_size = max(1, min(int(batch_size), 500))

    while max_candidates is None or processed < max_candidates:
        page_size = batch_size if max_candidates is None else min(batch_size, max_candidates - processed)
        candidates = db.scalars(
            select(DomainCandidate)
            .where(
                DomainCandidate.review_status == "auto_skipped",
                DomainCandidate.source == "openstreetmap_geofabrik_ny",
                DomainCandidate.id > last_id,
            )
            .order_by(DomainCandidate.id)
            .limit(page_size)
        ).all()
        if not candidates:
            break

        for candidate in candidates:
            last_id = candidate.id
            processed += 1
            evidence = dict(candidate.evidence or {})
            prior_check = dict(evidence.get("website_recheck") or {})
            if prior_check.get("completed"):
                attempts_so_far = int(prior_check.get("attempts") or 0)
                reason = prior_check.get("reason")
                identity_rules_outdated = (
                    reason == "website_content_identity_not_confirmed"
                    and int(prior_check.get("identity_check_version") or 0)
                    < WEBSITE_IDENTITY_CHECK_VERSION
                )
                retry_exhausted_transient = (
                    reason == "transient_failure_retry_exhausted"
                    and attempts_so_far < MAX_SKIPPED_WEBSITE_RECHECK_ATTEMPTS
                )
                # Older rows predate attempt counters. Reopen only recognizably
                # transient network failures, not 403s or cross-domain redirects.
                old_error = str(prior_check.get("error") or "").casefold()
                legacy_transient_markers = (
                    "timed out", "timeout", "ssl", "tls", "could not resolve",
                    "no address associated", "handshake failure", "connection reset",
                    "connection refused",
                )
                legacy_transient = (
                    reason == "website_unreachable_or_not_crawlable"
                    and attempts_so_far == 0
                    and any(marker in old_error for marker in legacy_transient_markers)
                )
                if not (identity_rules_outdated or retry_exhausted_transient or legacy_transient):
                    continue
                prior_check["completed"] = False

            firm = db.get(Firm, candidate.firm_id)
            url = normalize_url(candidate.candidate_url)
            if not firm or not url or not _is_eligible_firm_website(url):
                evidence["website_recheck"] = {
                    "completed": True,
                    "accepted": False,
                    "reason": "missing_firm_or_ineligible_website",
                }
                candidate.evidence = evidence
                totals["rejected_or_uncertain"] += 1
                continue

            try:
                site = inspect_candidate_website(url, max_pages=3)
            except Exception as exc:
                site = {
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                    "pages": 0,
                    "retryable": bool(
                        getattr(exc, "retryable", isinstance(exc, (httpx.TransportError, OSError)))
                    ),
                    "error_category": getattr(exc, "category", type(exc).__name__.lower()),
                }

            totals["checked"] += 1
            if not site.get("pages"):
                attempts = int(prior_check.get("attempts") or 0) + 1
                retryable = (
                    bool(site.get("retryable"))
                    and attempts < MAX_SKIPPED_WEBSITE_RECHECK_ATTEMPTS
                )
                evidence["website_recheck"] = {
                    "completed": not retryable,
                    "accepted": False,
                    "reason": (
                        "transient_failure_retry_scheduled"
                        if retryable
                        else "transient_failure_retry_exhausted"
                        if site.get("retryable")
                        else "website_unreachable_or_not_crawlable"
                    ),
                    "attempts": attempts,
                    "error": site.get("error"),
                    "error_category": site.get("error_category"),
                    "failure_reason": site.get("failure_reason"),
                    "last_http_status": site.get("last_http_status"),
                    "last_content_type": site.get("last_content_type"),
                    "last_final_url": site.get("last_final_url"),
                    "blocked": bool(site.get("blocked")),
                }
                candidate.evidence = evidence
                if retryable:
                    totals["retryable"] += 1
                else:
                    totals["unreachable"] += 1
                continue

            name_key = firm.normalized_name or normalize_name(firm.name)
            city_key = normalize_name(firm.city)
            cache_key = (name_key, city_key)
            if cache_key not in duplicate_cache:
                rows = db.scalars(
                    select(Firm).where(
                        Firm.normalized_name == name_key,
                        Firm.state == "NY",
                    )
                ).all()
                duplicate_cache[cache_key] = sum(
                    1 for item in rows if normalize_name(item.city) == city_key
                ) > 1
            match = _candidate_site_identity(
                firm, candidate, site, duplicate_name_city=duplicate_cache[cache_key]
            )
            evidence["website_recheck"] = {
                "completed": True,
                "identity_check_version": WEBSITE_IDENTITY_CHECK_VERSION,
                **match,
            }
            candidate.evidence = evidence

            if match["accepted"]:
                domain_name = registrable_domain(url)
                domain = db.scalar(
                    select(Domain).where(
                        Domain.firm_id == firm.id,
                        Domain.registrable_domain == domain_name,
                    )
                )
                if domain is None:
                    domain = Domain(
                        firm_id=firm.id,
                        domain=domain_name,
                        registrable_domain=domain_name,
                        website_url=url,
                        discovery_source=candidate.source,
                        confidence_score=max(
                            candidate.confidence_score,
                            float(match.get("header_score") or 0),
                        ),
                        verification_status="verified",
                        verification_evidence=evidence,
                    )
                    db.add(domain)
                    db.flush()
                else:
                    domain.website_url = url
                    domain.verification_status = "verified"
                    domain.verification_evidence = evidence
                candidate.review_status = "accepted"
                candidate.reviewed_at = utcnow()
                enqueue(
                    db,
                    f"crawl:{domain.id}:content-verified:{candidate.id}",
                    "crawl",
                    firm_id=firm.id,
                    domain_id=domain.id,
                    priority=85,
                )
                totals["accepted"] += 1
            else:
                totals["rejected_or_uncertain"] += 1

        db.commit()

    log.info("Skipped website candidate recheck finished: %s", totals)
    return totals


def enrich_nys_firms_from_osm(db, source_import_id: int) -> dict[str, int]:
    """Match NY-office attorney/company records to the public New York OSM extract."""
    try:
        import osmium  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "The NYS attorney import completed, but website enrichment requires PyOsmium. "
            "Rebuild the app image after pulling the NYS open-data branch."
        ) from exc

    source_import = db.get(SourceImport, source_import_id)
    if source_import is None:
        raise ValueError(f"NYS source import {source_import_id} does not exist.")

    pbf_path = Path(settings.import_dir) / f"nys_osm_{source_import_id}.osm.pbf"
    source_import.status = "enriching"
    source_import.error_message = None
    db.commit()

    totals = {
        "osm_law_offices": 0,
        "offices_with_website": 0,
        "offices_without_website": 0,
        "offices_with_email_tag": 0,
        "offices_without_firm_match": 0,
        "matched": 0,
        "domains_accepted": 0,
        "domains_already_present": 0,
        "auto_skipped_ambiguous": 0,
        "auto_skipped_low_confidence": 0,
        "non_firm_websites_skipped": 0,
        "review_candidates": 0,
    }
    since_commit = 0

    def process_office(office: dict[str, Any]) -> None:
        nonlocal since_commit
        if office.get("email"):
            # Count OSM email tags for diagnostics. Website crawling remains the
            # persisted email source; OSM-only email tags are not yet exported.
            totals["offices_with_email_tag"] += 1
        if normalize_state(office.get("state") or "NY") != "NY":
            return
        website = normalize_url(office.get("website"))
        if not website:
            totals["offices_without_website"] += 1
            return
        if not _is_eligible_firm_website(website):
            totals["non_firm_websites_skipped"] += 1
            return
        totals["offices_with_website"] += 1
        office["website"] = website
        matches = _rank_firm_matches(office, by_name, by_city)
        if not matches:
            totals["offices_without_firm_match"] += 1
            return
        totals["matched"] += 1
        for match in matches:
            outcome = _save_osm_match(db, office, match)
            if outcome == "accepted":
                totals["domains_accepted"] += 1
            elif outcome == "auto_skipped_ambiguous":
                totals["auto_skipped_ambiguous"] += 1
            elif outcome == "auto_skipped_low_confidence":
                totals["auto_skipped_low_confidence"] += 1
            elif outcome == "existing":
                totals["domains_already_present"] += 1
        since_commit += 1
        if since_commit >= 50:
            db.commit()
            since_commit = 0

    try:
        by_name, by_city = _load_ny_firm_index(db)
        if not by_name:
            source_import.status = "completed"
            db.commit()
            return totals
        if not pbf_path.exists():
            download_nys_osm_pbf(pbf_path)
        totals["osm_law_offices"] = scan_osm_law_offices(pbf_path, process_office)
        db.commit()
        from app.ingestion import enqueue
        enqueue(
            db,
            f"recheck-skipped-osm-candidates:{source_import_id}",
            "recheck_skipped_domains",
            priority=75,
        )
        source_import = db.get(SourceImport, source_import_id)
        if source_import is not None:
            source_import.status = "completed"
            source_import.error_message = None
            db.commit()
        log.info("NYS OpenStreetMap enrichment finished: %s", totals)
        return totals
    except Exception as exc:
        db.rollback()
        source_import = db.get(SourceImport, source_import_id)
        if source_import is not None:
            source_import.status = "enrichment_failed"
            source_import.error_message = str(exc)[:2000]
            db.commit()
        raise
    finally:
        # Keep a complete PBF after a failed run so a retry does not download it
        # again; remove it after a successful parse to conserve persistent storage.
        if source_import is not None and source_import.status == "completed":
            pbf_path.unlink(missing_ok=True)
