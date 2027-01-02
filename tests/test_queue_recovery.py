from datetime import timedelta
from app.jobs import claim_next_job
from app.models import CrawlJob, PipelineState, utcnow

def test_expired_worker_lease_is_reclaimed(db_session):
    job=CrawlJob(dedupe_key="recover:1",job_type="discover",status="running",
                 worker_id="dead-worker",attempts=1,lease_expires_at=utcnow()-timedelta(seconds=5))
    db_session.add(job)
    db_session.add(PipelineState(id=1,mode="running"))
    db_session.commit()
    claimed=claim_next_job(db_session,"healthy-worker")
    assert claimed is not None
    assert claimed.id==job.id
    assert claimed.worker_id=="healthy-worker"
    assert claimed.status=="running"
    assert claimed.attempts==2

def test_paused_pipeline_does_not_claim_jobs(db_session):
    db_session.add(PipelineState(id=1,mode="paused"))
    queued=CrawlJob(dedupe_key="paused:1",job_type="discover",status="queued")
    db_session.add(queued)
    db_session.commit()
    assert claim_next_job(db_session,"worker") is None
    assert db_session.get(CrawlJob,queued.id).status=="queued"

def test_crawl_concurrency_cap_does_not_block_import_jobs(db_session,monkeypatch):
    import app.jobs as jobs
    monkeypatch.setattr(jobs.settings,"crawl_global_concurrency",1)
    db_session.add(PipelineState(id=1,mode="running"))
    db_session.add(CrawlJob(dedupe_key="active:crawl",job_type="crawl",status="running",
                            worker_id="worker-a",lease_expires_at=utcnow()+timedelta(minutes=2)))
    import_job=CrawlJob(dedupe_key="queued:import",job_type="import",status="queued",priority=50)
    db_session.add(import_job)
    db_session.commit()
    claimed=claim_next_job(db_session,"worker-b")
    assert claimed is not None
    assert claimed.job_type=="import"
    assert claimed.id==import_job.id



def test_two_workers_do_not_claim_crawl_jobs_for_same_domain(db_session):
    from app.models import Domain, Firm

    firm = Firm(
        name="Concurrent Law Firm",
        normalized_name="concurrent law firm",
        identity_key="test:concurrent-law-firm",
    )
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id,
        domain="concurrent.example",
        registrable_domain="concurrent.example",
        website_url="https://concurrent.example",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    first = CrawlJob(
        dedupe_key="concurrent:crawl:1",
        job_type="crawl",
        domain_id=domain.id,
        firm_id=firm.id,
        status="queued",
    )
    second = CrawlJob(
        dedupe_key="concurrent:crawl:2",
        job_type="crawl",
        domain_id=domain.id,
        firm_id=firm.id,
        status="queued",
    )
    db_session.add_all([first, second])
    db_session.add(PipelineState(id=1, mode="running"))
    db_session.commit()

    claimed = claim_next_job(db_session, "worker-a")
    assert claimed is not None
    assert claimed.domain_id == domain.id
    assert claim_next_job(db_session, "worker-b") is None
    statuses = {
        db_session.get(CrawlJob, first.id).status,
        db_session.get(CrawlJob, second.id).status,
    }
    assert statuses == {"running", "queued"}


def test_running_job_with_missing_lease_is_recovered(db_session):
    db_session.add(PipelineState(id=1, mode="running"))
    job = CrawlJob(
        dedupe_key="recover:null-lease",
        job_type="discover",
        status="running",
        worker_id="dead-worker",
        attempts=1,
        lease_expires_at=None,
    )
    db_session.add(job)
    db_session.commit()

    claimed = claim_next_job(db_session, "healthy-worker")

    assert claimed is not None
    assert claimed.id == job.id
    assert claimed.worker_id == "healthy-worker"
    assert claimed.attempts == 2


def test_two_firm_records_for_same_website_share_crawl_lock(db_session):
    from app.models import Domain, Firm

    domains = []
    for suffix, firm_name in (
        ("same-site-a", "Same Website Firm A"),
        ("same-site-b", "Same Website Firm B"),
    ):
        firm = Firm(
            name=firm_name,
            normalized_name=firm_name.casefold(),
            identity_key=f"test:{suffix}",
        )
        db_session.add(firm)
        db_session.flush()
        domain = Domain(
            firm_id=firm.id,
            domain="sharedwebsite.example",
            registrable_domain="sharedwebsite.example",
            website_url="https://sharedwebsite.example",
            discovery_source="test",
            verification_status="verified",
        )
        db_session.add(domain)
        db_session.flush()
        domains.append(domain)

    jobs = [
        CrawlJob(
            dedupe_key=f"shared-site-crawl:{index}",
            job_type="crawl",
            domain_id=domain.id,
            firm_id=domain.firm_id,
            status="queued",
        )
        for index, domain in enumerate(domains)
    ]
    db_session.add_all(jobs)
    db_session.add(PipelineState(id=1, mode="running"))
    db_session.commit()

    first = claim_next_job(db_session, "worker-a")
    second = claim_next_job(db_session, "worker-b")

    assert first is not None
    assert second is None
    assert db_session.get(CrawlJob, jobs[0].id).status == "running"
    assert db_session.get(CrawlJob, jobs[1].id).status == "queued"
