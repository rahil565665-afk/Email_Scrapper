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
