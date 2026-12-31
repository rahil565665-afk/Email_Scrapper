from types import SimpleNamespace

from app import worker
from app.models import CrawlJob, Domain, DomainCandidate, Firm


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
