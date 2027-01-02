from types import SimpleNamespace

from app import worker
from app.models import CrawlJob, CrawlUrl, Domain, DomainCandidate, Firm


def _firm(db_session):
    firm = Firm(
        name="Example Legal Group",
        normalized_name="example legal group",
        identity_key="test:example-legal-group",
        city="New York",
        state="NY",
    )
    db_session.add(firm)
    db_session.flush()
    return firm


def test_generic_discovery_auto_accepts_supported_domain_and_queues_crawl(db_session, monkeypatch):
    firm = _firm(db_session)
    match = {
        "url": "https://examplelegalgroup.com",
        "domain": "examplelegalgroup.com",
        "score": 95,
        "evidence": {"name_similarity_percent": 100, "city_match": True},
        "auto_accept": True,
    }
    monkeypatch.setattr(worker, "discover_candidates", lambda _firm_info: [(match, "test_provider")])

    result = worker.process_job(db_session, SimpleNamespace(job_type="discover", firm_id=firm.id))

    domain = db_session.query(Domain).one()
    candidate = db_session.query(DomainCandidate).one()
    crawl = db_session.query(CrawlJob).filter_by(job_type="crawl", domain_id=domain.id).one()
    assert result == {"accepted": 1, "reused": 0, "auto_skipped": 0}
    assert candidate.review_status == "accepted"
    assert crawl.status == "queued"


def test_generic_discovery_skips_weak_candidate_without_manual_review(db_session, monkeypatch):
    firm = _firm(db_session)
    match = {
        "url": "https://unrelated-example.com",
        "domain": "unrelated-example.com",
        "score": 50,
        "evidence": {"name_similarity_percent": 70, "city_match": False},
        "auto_accept": False,
        "auto_skip_reason": "insufficient_identity_evidence",
    }
    monkeypatch.setattr(worker, "discover_candidates", lambda _firm_info: [(match, "test_provider")])

    result = worker.process_job(db_session, SimpleNamespace(job_type="discover", firm_id=firm.id))

    candidate = db_session.query(DomainCandidate).one()
    assert result == {"accepted": 0, "reused": 0, "auto_skipped": 1}
    assert candidate.review_status == "auto_skipped"
    assert db_session.query(Domain).count() == 0


def test_crawl_job_queues_continuation_when_more_urls_remain(db_session, monkeypatch):
    firm = _firm(db_session)
    domain = Domain(
        firm_id=firm.id,
        domain="examplelegalgroup.com",
        registrable_domain="examplelegalgroup.com",
        website_url="https://examplelegalgroup.com",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    db_session.add(
        CrawlUrl(
            domain_id=domain.id,
            url="https://examplelegalgroup.com/contact",
            depth=1,
            priority=100,
            status="queued",
        )
    )
    db_session.commit()

    monkeypatch.setattr(worker, "seed_common_crawl_urls", lambda _db, _domain: 0)
    monkeypatch.setattr(worker, "crawl_verified_domain", lambda _db, _domain: {"pages": 8, "emails": 0})

    job = SimpleNamespace(job_type="crawl", domain_id=domain.id, id=12345)
    result = worker.process_job(db_session, job)

    continuation = db_session.query(CrawlJob).filter_by(
        dedupe_key=f"crawl:{domain.id}:continuation:{job.id}"
    ).one()
    assert result == {"pages": 8, "emails": 0, "continuation_queued": True}
    assert continuation.status == "queued"
    assert continuation.domain_id == domain.id
    assert continuation.firm_id == firm.id


def test_crawl_job_does_not_queue_continuation_when_no_urls_remain(db_session, monkeypatch):
    firm = _firm(db_session)
    domain = Domain(
        firm_id=firm.id,
        domain="examplelegalgroup.com",
        registrable_domain="examplelegalgroup.com",
        website_url="https://examplelegalgroup.com",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.commit()

    monkeypatch.setattr(worker, "seed_common_crawl_urls", lambda _db, _domain: 0)
    monkeypatch.setattr(worker, "crawl_verified_domain", lambda _db, _domain: {"pages": 3, "emails": 1})

    job = SimpleNamespace(job_type="crawl", domain_id=domain.id, id=12346)
    result = worker.process_job(db_session, job)

    assert result == {"pages": 3, "emails": 1, "continuation_queued": False}
    assert db_session.query(CrawlJob).filter_by(domain_id=domain.id).count() == 0



def test_blocked_crawl_does_not_schedule_continuation(db_session, monkeypatch):
    firm = _firm(db_session)
    domain = Domain(
        firm_id=firm.id,
        domain="blockedfirm.example",
        registrable_domain="blockedfirm.example",
        website_url="https://blockedfirm.example",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    db_session.add(
        CrawlUrl(
            domain_id=domain.id,
            url="https://blockedfirm.example/contact",
            depth=1,
            priority=100,
            status="queued",
        )
    )
    db_session.commit()

    monkeypatch.setattr(worker, "seed_common_crawl_urls", lambda _db, _domain: 0)
    monkeypatch.setattr(
        worker,
        "crawl_verified_domain",
        lambda _db, _domain: {"pages": 0, "emails": 0, "blocked": True},
    )
    job = SimpleNamespace(job_type="crawl", domain_id=domain.id, id=12347)

    result = worker.process_job(db_session, job)

    assert result["blocked"] is True
    assert db_session.query(CrawlJob).filter_by(domain_id=domain.id).count() == 0



def test_worker_schedules_delayed_recheck_after_transient_failures(db_session, monkeypatch):
    monkeypatch.setattr(
        "app.nys_source.recheck_skipped_website_candidates",
        lambda _db: {"checked": 1, "retryable": 1},
    )
    job = SimpleNamespace(job_type="recheck_skipped_domains", id=98765)

    result = worker.process_job(db_session, job)

    retry = db_session.query(CrawlJob).filter_by(
        dedupe_key="recheck-skipped-osm-candidates:retry:98765"
    ).one()
    assert result["retryable"] == 1
    assert retry.status == "queued"
    assert retry.next_retry_at is not None
