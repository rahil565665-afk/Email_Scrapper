"""PostgreSQL-only tests for the production job-claiming protocol.

Set TEST_DATABASE_URL to a disposable database. The GitHub Actions job provisions
an ephemeral PostgreSQL service for this module.
"""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.jobs import claim_next_job
from app.models import Base, CrawlJob, Domain, Firm, PipelineState

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


@pytest.fixture
def postgres_sessions():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not configured")
    engine = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    try:
        yield factory
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def _create_firm_and_domain(db, suffix: str):
    firm = Firm(
        name=f"Concurrent Firm {suffix}",
        normalized_name=f"concurrent firm {suffix}",
        identity_key=f"postgres-concurrent:{suffix}",
        city="New York",
        state="NY",
    )
    db.add(firm)
    db.flush()
    domain = Domain(
        firm_id=firm.id,
        domain=f"{suffix}.example",
        registrable_domain=f"{suffix}.example",
        website_url=f"https://{suffix}.example",
        discovery_source="postgres-integration-test",
        verification_status="verified",
    )
    db.add(domain)
    db.flush()
    return firm, domain


def test_postgres_workers_cannot_claim_same_domain_concurrently(postgres_sessions):
    with postgres_sessions() as db:
        db.add(PipelineState(id=1, mode="running"))
        firm, domain = _create_firm_and_domain(db, "same-domain")
        for number in (1, 2):
            db.add(
                CrawlJob(
                    dedupe_key=f"postgres-same-domain:{number}",
                    job_type="crawl",
                    firm_id=firm.id,
                    domain_id=domain.id,
                    status="queued",
                )
            )
        db.commit()

    barrier = Barrier(2)

    def claim(worker_id: str):
        with postgres_sessions() as db:
            barrier.wait(timeout=10)
            job = claim_next_job(db, worker_id)
            return job.id if job else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ("postgres-worker-a", "postgres-worker-b")))

    assert sum(result is not None for result in results) == 1

    with postgres_sessions() as db:
        jobs = db.query(CrawlJob).filter(CrawlJob.job_type == "crawl").all()
        assert sorted(job.status for job in jobs) == ["queued", "running"]



def test_postgres_workers_create_singleton_pipeline_state_safely(postgres_sessions):
    with postgres_sessions() as db:
        for suffix in ("fresh-a", "fresh-b"):
            firm, domain = _create_firm_and_domain(db, suffix)
            db.add(
                CrawlJob(
                    dedupe_key=f"postgres-fresh-state:{suffix}",
                    job_type="discover",
                    firm_id=firm.id,
                    status="queued",
                )
            )
        db.commit()

    barrier = Barrier(2)

    def claim(worker_id: str):
        with postgres_sessions() as db:
            barrier.wait(timeout=10)
            job = claim_next_job(db, worker_id)
            return job.id if job else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, ("fresh-worker-a", "fresh-worker-b")))

    assert all(result is not None for result in results)
    assert len(set(results)) == 2

    with postgres_sessions() as db:
        assert db.query(PipelineState).count() == 1
        assert db.query(CrawlJob).filter(CrawlJob.status == "running").count() == 2


def test_postgres_serializes_crawls_for_same_registrable_website(postgres_sessions):
    with postgres_sessions() as db:
        db.add(PipelineState(id=1, mode="running"))
        domains = []
        for suffix in ("same-site-a", "same-site-b"):
            firm, _ = _create_firm_and_domain(db, suffix)
            domain = Domain(
                firm_id=firm.id,
                domain="shared-registrable.example",
                registrable_domain="shared-registrable.example",
                website_url="https://shared-registrable.example",
                discovery_source="postgres-integration-test",
                verification_status="verified",
            )
            db.add(domain)
            db.flush()
            domains.append(domain)
        for number, domain in enumerate(domains, start=1):
            db.add(
                CrawlJob(
                    dedupe_key=f"postgres-shared-website:{number}",
                    job_type="crawl",
                    firm_id=domain.firm_id,
                    domain_id=domain.id,
                    status="queued",
                )
            )
        db.commit()

    with postgres_sessions() as db:
        first = claim_next_job(db, "same-site-worker-a")
    with postgres_sessions() as db:
        second = claim_next_job(db, "same-site-worker-b")

    assert first is not None
    assert second is None

    with postgres_sessions() as db:
        jobs = db.query(CrawlJob).filter(CrawlJob.job_type == "crawl").all()
        assert sorted(job.status for job in jobs) == ["queued", "running"]
