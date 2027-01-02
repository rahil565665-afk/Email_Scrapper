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
    assert result["pages"] == 8
    assert result["emails"] == 0
    assert result["continuation_queued"] is True
    assert result["common_crawl_deferred_pending_urls"] is True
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

    assert result["pages"] == 3
    assert result["emails"] == 1
    assert result["continuation_queued"] is False
    assert result["common_crawl_skipped_after_email"] is True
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



def test_verified_domain_refresh_requeues_completed_child_job_after_partial_sweep(db_session):
    from app.models import CrawlJob, CrawlUrl, Domain, utcnow

    firm = _firm(db_session)
    domain = Domain(
        firm_id=firm.id,
        domain="refreshretry.example",
        registrable_domain="refreshretry.example",
        website_url="https://refreshretry.example",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    url = CrawlUrl(
        domain_id=domain.id,
        url="https://refreshretry.example/contact",
        depth=1,
        status="completed",
    )
    child = CrawlJob(
        dedupe_key=f"crawl:{domain.id}:email-quality-refresh:v1",
        job_type="crawl",
        firm_id=firm.id,
        domain_id=domain.id,
        status="completed",
        attempts=1,
        completed_at=utcnow(),
    )
    db_session.add_all([url, child])
    db_session.commit()

    result = worker.refresh_verified_domain_crawls(db_session)

    assert result["domains_checked"] == 1
    assert result["crawl_jobs_queued"] == 1
    assert db_session.get(CrawlUrl, url.id).status == "queued"
    assert db_session.get(CrawlJob, child.id).status == "queued"
    assert db_session.get(CrawlJob, child.id).attempts == 0
    assert db_session.get(CrawlJob, child.id).completed_at is None


def test_common_crawl_enrichment_is_skipped_when_verified_email_exists(db_session, monkeypatch):
    firm = _firm(db_session)
    domain = Domain(
        firm_id=firm.id,
        domain="earlyexit.example",
        registrable_domain="earlyexit.example",
        website_url="https://earlyexit.example",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.commit()

    calls = []
    monkeypatch.setattr(worker, "crawl_verified_domain", lambda *_args: {"pages": 1, "emails": 1})
    monkeypatch.setattr(
        worker,
        "seed_common_crawl_urls",
        lambda *_args: calls.append("common_crawl") or 0,
    )

    result = worker.process_job(
        db_session,
        SimpleNamespace(job_type="crawl", domain_id=domain.id, id=22331),
    )

    assert result["common_crawl_skipped_after_email"] is True
    assert calls == []


def test_common_crawl_enrichment_runs_only_after_no_verified_email(db_session, monkeypatch):
    firm = _firm(db_session)
    domain = Domain(
        firm_id=firm.id,
        domain="fallbackcrawl.example",
        registrable_domain="fallbackcrawl.example",
        website_url="https://fallbackcrawl.example",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.commit()

    calls = []
    monkeypatch.setattr(worker, "crawl_verified_domain", lambda *_args: {"pages": 20, "emails": 0})
    monkeypatch.setattr(
        worker,
        "seed_common_crawl_urls",
        lambda *_args: calls.append("common_crawl") or 2,
    )

    result = worker.process_job(
        db_session,
        SimpleNamespace(job_type="crawl", domain_id=domain.id, id=22332),
    )

    assert result["common_crawl_urls_seeded"] == 2
    assert calls == ["common_crawl"]


def test_page_request_budget_skips_common_crawl_and_continuation(db_session, monkeypatch):
    firm = _firm(db_session)
    domain = Domain(
        firm_id=firm.id,
        domain="budgetedfirm.example",
        registrable_domain="budgetedfirm.example",
        website_url="https://budgetedfirm.example",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    db_session.add(
        CrawlUrl(
            domain_id=domain.id,
            url="https://budgetedfirm.example/extra-contact",
            depth=1,
            priority=10,
            status="queued",
        )
    )
    db_session.commit()

    common_crawl_calls = []
    monkeypatch.setattr(
        worker,
        "crawl_verified_domain",
        lambda *_args: {"pages": 8, "emails": 0, "page_request_budget_reached": True},
    )
    monkeypatch.setattr(
        worker,
        "seed_common_crawl_urls",
        lambda *_args: common_crawl_calls.append(True) or 0,
    )

    result = worker.process_job(
        db_session,
        SimpleNamespace(job_type="crawl", domain_id=domain.id, id=22333),
    )

    assert result["page_request_budget_reached"] is True
    assert result["common_crawl_skipped_after_page_budget"] is True
    assert result["continuation_queued"] is False
    assert common_crawl_calls == []
    assert db_session.query(CrawlJob).filter_by(domain_id=domain.id).count() == 0
