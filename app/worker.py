import logging, os, socket, threading, time, uuid
from datetime import timedelta
from app.config import settings
from app.commoncrawl import seed_common_crawl_urls
from app.crawler import crawl_verified_domain
from app.db import SessionLocal
from app.discovery import discover_candidates
from sqlalchemy import select, update

from app.ingestion import process_import, enqueue
from app.jobs import claim_next_job, complete_job, fail_job, renew_lease, write_heartbeat
from app.models import CrawlJob, CrawlUrl, Domain, DomainCandidate, Email, EmailObservation, Firm, SuppressionEntry, utcnow
logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"),format="%(asctime)s %(levelname)s %(name)s %(message)s")
log=logging.getLogger("email_scrapper.worker")
class LeaseKeeper(threading.Thread):
    def __init__(self,job_id,worker_id):
        super().__init__(daemon=True); self.job_id=job_id; self.worker_id=worker_id; self.stop_event=threading.Event()
    def run(self):
        while not self.stop_event.wait(settings.worker_heartbeat_seconds):
            db=SessionLocal()
            try:
                if not renew_lease(db,self.job_id,self.worker_id): return
                write_heartbeat(db,self.worker_id,self.job_id,socket.gethostname())
            except Exception: log.exception("Lease heartbeat failed")
            finally: db.close()
    def stop(self): self.stop_event.set()
def process_job(db,job):
    if job.job_type=="import":
        if not job.source_import_id: raise ValueError("Import job missing source import ID")
        return process_import(db,job.source_import_id)
    if job.job_type=="nys_download":
        if not job.source_import_id: raise ValueError("NYS download job missing source import ID")
        from app.nys_source import queue_nys_registration_import
        return queue_nys_registration_import(db,job.source_import_id)
    if job.job_type=="nys_osm_enrich":
        if not job.source_import_id: raise ValueError("NYS OSM enrichment job missing source import ID")
        from app.nys_source import enrich_nys_firms_from_osm
        return enrich_nys_firms_from_osm(db,job.source_import_id)
    if job.job_type == "discover":
        firm = db.get(Firm, job.firm_id)
        if not firm:
            return {"missing_firm": True}

        info = {
            "name": firm.name,
            "city": firm.city,
            "state": firm.state,
            "address": firm.address,
            "phone": firm.phone,
            "zip_code": firm.zip_code,
        }
        totals = {"accepted": 0, "reused": 0, "auto_skipped": 0}

        for match, source in discover_candidates(info):
            candidate = db.query(DomainCandidate).filter_by(
                firm_id=firm.id,
                candidate_url=match["url"],
            ).one_or_none()
            if candidate is not None and candidate.review_status == "rejected":
                continue

            domain = db.query(Domain).filter_by(
                firm_id=firm.id,
                registrable_domain=match["domain"],
            ).one_or_none()
            can_crawl = bool(domain is not None or match["auto_accept"])
            decision = "reused_existing_domain" if domain is not None else (
                "accepted" if can_crawl else "auto_skipped"
            )
            evidence = {
                **match["evidence"],
                "automatic_decision": decision,
                "automatic_decision_reason": match.get("auto_skip_reason"),
            }

            if can_crawl:
                if domain is None:
                    domain = Domain(
                        firm_id=firm.id,
                        domain=match["domain"],
                        registrable_domain=match["domain"],
                        website_url=match["url"],
                        discovery_source=source,
                        confidence_score=match["score"],
                        verification_status="verified",
                        verification_evidence=evidence,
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
                    priority=100,
                )
                if candidate is None:
                    candidate = DomainCandidate(
                        firm_id=firm.id,
                        candidate_url=match["url"],
                        source=source,
                        confidence_score=match["score"],
                        evidence=evidence,
                        review_status="accepted",
                        reviewed_at=utcnow(),
                    )
                    db.add(candidate)
                else:
                    candidate.confidence_score = max(candidate.confidence_score, match["score"])
                    candidate.evidence = evidence
                    candidate.review_status = "accepted"
                    candidate.reviewed_at = utcnow()
            else:
                totals["auto_skipped"] += 1
                if candidate is None:
                    candidate = DomainCandidate(
                        firm_id=firm.id,
                        candidate_url=match["url"],
                        source=source,
                        confidence_score=match["score"],
                        evidence=evidence,
                        review_status="auto_skipped",
                        reviewed_at=utcnow(),
                    )
                    db.add(candidate)
                else:
                    candidate.confidence_score = max(candidate.confidence_score, match["score"])
                    candidate.evidence = evidence
                    candidate.review_status = "auto_skipped"
                    candidate.reviewed_at = utcnow()

        db.commit()
        return totals
    if job.job_type == "auto_review_pending_domains":
        from app.nys_source import auto_resolve_legacy_pending_candidates

        return auto_resolve_legacy_pending_candidates(db)
    if job.job_type == "recheck_skipped_domains":
        from app.nys_source import recheck_skipped_website_candidates

        result = recheck_skipped_website_candidates(db)
        if result.get("retryable", 0):
            retry_key = f"recheck-skipped-osm-candidates:retry:{job.id}"
            enqueue(db, retry_key, "recheck_skipped_domains", priority=60)
            retry_job = db.scalar(
                select(CrawlJob).where(CrawlJob.dedupe_key == retry_key)
            )
            if retry_job is not None and retry_job.status == "queued":
                retry_job.next_retry_at = utcnow() + timedelta(minutes=15)
            db.commit()
            log.info(
                "Scheduled a follow-up website-candidate inspection after transient failures: %s",
                result["retryable"],
            )
        return result
    if job.job_type == "refresh_verified_crawls":
        return refresh_verified_domain_crawls(db)
    if job.job_type == "crawl":
        domain = db.get(Domain, job.domain_id)
        if not domain:
            raise ValueError("Crawl job references a missing domain")

        result = crawl_verified_domain(db, domain)
        # Common Crawl is an optional, potentially slow enrichment source.
        # Only query it after the ordinary URL queue is exhausted and no
        # MX-verified address was found; do not delay normal queued pages.
        pending_normal_url = db.scalar(
            select(CrawlUrl.id)
            .where(CrawlUrl.domain_id == domain.id, CrawlUrl.status == "queued")
            .limit(1)
        )
        if result.get("page_request_budget_reached"):
            result = {**result, "common_crawl_skipped_after_page_budget": True}
        elif result.get("blocked"):
            result = {**result, "common_crawl_skipped_after_block": True}
        elif result.get("emails"):
            result = {**result, "common_crawl_skipped_after_email": True}
        elif pending_normal_url is not None:
            result = {**result, "common_crawl_deferred_pending_urls": True}
        else:
            common_crawl_started = time.monotonic()
            common_crawl_urls = seed_common_crawl_urls(db, domain)
            result = {
                **result,
                "common_crawl_urls_seeded": common_crawl_urls,
                "common_crawl_seconds": round(time.monotonic() - common_crawl_started, 3),
            }

        # A crawl run is deliberately bounded to crawl_max_pages. If eligible
        # same-domain URLs remain in the durable URL queue after that batch,
        # schedule another durable job rather than leaving the worker idle with
        # URLs that can never be claimed. The current job ID makes each batch's
        # continuation key unique and keeps retries/idempotency safe.
        pending_url_id = db.scalar(
            select(CrawlUrl.id)
            .where(CrawlUrl.domain_id == domain.id, CrawlUrl.status == "queued")
            .limit(1)
        )
        # A positive email count includes an address found in this run or an
        # existing unsuppressed MX-qualified observation. The crawler deliberately
        # stops in either case; never turn stale queued URLs into an endless chain
        # of zero-page continuation jobs.
        has_qualified_email = (
            bool(result.get("emails"))
            or bool(result.get("stopped_after_verified_email"))
            or bool(result.get("already_had_verified_email"))
        )
        if (
            pending_url_id is not None
            and not has_qualified_email
            and not result.get("blocked")
            and not result.get("page_request_budget_reached")
        ):
            continuation_key = f"crawl:{domain.id}:continuation:{job.id}"
            enqueue(
                db,
                continuation_key,
                "crawl",
                firm_id=domain.firm_id,
                domain_id=domain.id,
                priority=80,
            )
            db.commit()
            result = {**result, "continuation_queued": True}
        else:
            result = {**result, "continuation_queued": False}
        return result
    raise ValueError(f"Unsupported job type: {job.job_type}")
def run_once(worker_id=None):
    worker_id=worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
    db=SessionLocal()
    try:
        write_heartbeat(db,worker_id,None,socket.gethostname())
        job=claim_next_job(db,worker_id)
        if not job: return False
        queue_wait_seconds = max(0.0, (utcnow() - job.created_at).total_seconds()) if job.created_at else 0.0
        write_heartbeat(db,worker_id,job.id,socket.gethostname())
        keeper=LeaseKeeper(job.id,worker_id); keeper.start()
        job_started=time.monotonic()
        try:
            result=process_job(db,job); complete_job(db,job.id,worker_id)
            log.info(
                "Completed job %s (%s); queue_wait=%.3fs run_time=%.3fs result=%s",
                job.id,
                job.job_type,
                queue_wait_seconds,
                time.monotonic()-job_started,
                result,
            )
        except Exception as exc:
            log.exception("Job %s failed",job.id)
            fail_job(db,job,worker_id,exc,retryable=getattr(exc,"retryable",True),
                retry_after_seconds=getattr(exc,"retry_after_seconds",None))
        finally:
            keeper.stop(); keeper.join(timeout=2)
        write_heartbeat(db,worker_id,None,socket.gethostname()); return True
    finally: db.close()
def _queue_legacy_candidate_resolution() -> None:
    """Queue one idempotent sweep for pending candidates created by older releases."""
    db = SessionLocal()
    try:
        pending_id = db.scalar(
            select(DomainCandidate.id)
            .where(DomainCandidate.review_status == "pending")
            .limit(1)
        )
        if pending_id is not None:
            enqueue(
                db,
                "auto-resolve-legacy-domain-candidates:v1",
                "auto_review_pending_domains",
                priority=90,
            )
            db.commit()
    except Exception:
        db.rollback()
        log.exception("Could not queue automatic resolution of legacy domain candidates")
    finally:
        db.close()



def _queue_skipped_candidate_recheck() -> None:
    """Queue one checkpointed pass over legacy skipped OSM website candidates."""
    db = SessionLocal()
    try:
        candidate_id = db.scalar(
            select(DomainCandidate.id)
            .where(
                DomainCandidate.review_status == "auto_skipped",
                DomainCandidate.source == "openstreetmap_geofabrik_ny",
            )
            .limit(1)
        )
        if candidate_id is not None:
            enqueue(
                db,
                "recheck-skipped-osm-candidates:legacy-v1",
                "recheck_skipped_domains",
                priority=75,
            )
            db.commit()
    except Exception:
        db.rollback()
        log.exception("Could not queue skipped website candidate recheck")
    finally:
        db.close()




def refresh_verified_domain_crawls(db) -> dict[str, int]:
    """Requeue completed URLs and refresh verified sites idempotently."""
    totals = {
        "domains_checked": 0,
        "crawl_jobs_queued": 0,
        "active_jobs_reused": 0,
        "already_qualified": 0,
    }
    domains = db.scalars(
        select(Domain).where(Domain.verification_status == "verified").order_by(Domain.id)
    ).all()

    # A refresh exists to recheck sites that still lack a usable public contact.
    # Do not reopen completed URLs for domains that already have an unsuppressed
    # syntax/DNS/MX-qualified address; the site contract is one contact per site.
    qualified_domains = set(
        db.scalars(
            select(Domain.registrable_domain)
            .join(EmailObservation, EmailObservation.domain_id == Domain.id)
            .join(Email, Email.id == EmailObservation.email_id)
            .where(
                Domain.verification_status == "verified",
                Email.syntax_status == "valid",
                Email.dns_status == "resolved",
                Email.mx_status == "mx_found",
                ~Email.normalized_email.in_(select(SuppressionEntry.normalized_email)),
            )
            .distinct()
        ).all()
    )

    for index, domain in enumerate(domains, start=1):
        totals["domains_checked"] += 1
        if domain.registrable_domain in qualified_domains:
            totals["already_qualified"] += 1
            continue

        db.execute(
            update(CrawlUrl)
            .where(CrawlUrl.domain_id == domain.id, CrawlUrl.status == "completed")
            .values(status="queued", last_error=None)
        )

        refresh_key = f"crawl:{domain.id}:email-quality-refresh:v1"
        refresh_job = db.scalar(
            select(CrawlJob).where(CrawlJob.dedupe_key == refresh_key)
        )
        active_job = db.scalar(
            select(CrawlJob.id).where(
                CrawlJob.domain_id == domain.id,
                CrawlJob.job_type == "crawl",
                CrawlJob.status.in_(("queued", "retryable", "running")),
            ).limit(1)
        )
        if active_job:
            totals["active_jobs_reused"] += 1
        elif refresh_job is not None:
            # A retried global refresh may encounter a child job that completed
            # before the global sweep failed. URLs were just requeued above, so
            # the completed child must be made claimable again.
            refresh_job.status = "queued"
            refresh_job.attempts = 0
            refresh_job.worker_id = None
            refresh_job.lease_expires_at = None
            refresh_job.next_retry_at = None
            refresh_job.started_at = None
            refresh_job.completed_at = None
            refresh_job.last_error = None
            totals["crawl_jobs_queued"] += 1
        else:
            enqueue(
                db,
                refresh_key,
                "crawl",
                firm_id=domain.firm_id,
                domain_id=domain.id,
                priority=75,
            )
            totals["crawl_jobs_queued"] += 1

        if index % 25 == 0:
            db.commit()
    db.commit()
    log.info("Verified-domain email quality refresh queued: %s", totals)
    return totals


def _queue_verified_domain_refresh() -> None:
    """Queue one durable re-crawl sweep after the parser/validation improvements."""
    db = SessionLocal()
    try:
        verified_id = db.scalar(
            select(Domain.id).where(Domain.verification_status == "verified").limit(1)
        )
        if verified_id is not None:
            enqueue(
                db, "refresh-verified-domains-after-email-quality-v1",
                "refresh_verified_crawls", priority=70,
            )
            db.commit()
    except Exception:
        db.rollback()
        log.exception("Could not queue verified-domain email quality refresh")
    finally:
        db.close()


def main():
    worker_id=f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"; log.info("Worker started: %s",worker_id)
    _queue_legacy_candidate_resolution()
    _queue_skipped_candidate_recheck()
    _queue_verified_domain_refresh()
    while True:
        try:
            if not run_once(worker_id): time.sleep(settings.worker_poll_seconds)
        except KeyboardInterrupt: break
        except Exception: log.exception("Worker loop failed"); time.sleep(settings.worker_poll_seconds)
if __name__=="__main__": main()
