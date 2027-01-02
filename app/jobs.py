from datetime import timedelta
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.orm import Session
from app.config import settings
from app.models import CrawlJob, Domain, ErrorLog, PipelineState, WorkerHeartbeat, utcnow

def pipeline_mode(db:Session)->str:
    state=db.get(PipelineState,1)
    if state is None:
        state=PipelineState(id=1,mode="running"); db.add(state); db.commit()
    return state.mode
def set_pipeline_mode(db:Session,mode:str)->None:
    if mode not in {"running","paused","stopped"}: raise ValueError("Invalid pipeline mode")
    state=db.get(PipelineState,1)
    if state is None: db.add(PipelineState(id=1,mode=mode))
    else: state.mode=mode
    db.commit()
def write_heartbeat(db:Session,worker_id:str,job_id:int|None=None,hostname:str|None=None)->None:
    item=db.get(WorkerHeartbeat,worker_id)
    if item is None: item=WorkerHeartbeat(worker_id=worker_id); db.add(item)
    item.last_seen_at=utcnow(); item.current_job_id=job_id; item.hostname=hostname; db.commit()
def renew_lease(db:Session,job_id:int,worker_id:str)->bool:
    result=db.execute(update(CrawlJob).where(CrawlJob.id==job_id,CrawlJob.worker_id==worker_id,CrawlJob.status=="running")
        .values(lease_expires_at=utcnow()+timedelta(seconds=settings.worker_lease_seconds)))
    db.commit(); return bool(result.rowcount)
def claim_next_job(db: Session, worker_id: str) -> CrawlJob | None:
    now = utcnow()

    # Serialize even the first-time singleton-row creation. Two workers may
    # start together against a fresh database; locking after a missing-row
    # read would let both race on PipelineState(id=1).
    is_postgresql = db.get_bind().dialect.name == "postgresql"
    if is_postgresql:
        db.execute(text("SELECT pg_advisory_xact_lock(739182640)"))

    state = db.get(PipelineState, 1)
    if state is None:
        state = PipelineState(id=1, mode="running")
        db.add(state)
        db.flush()

    # Reap expired (and malformed NULL-lease) jobs while holding the same lock
    # used for claims. This prevents multiple workers from racing the same lease.
    expired = db.scalars(
        select(CrawlJob)
        .where(
            CrawlJob.status == "running",
            or_(CrawlJob.lease_expires_at.is_(None), CrawlJob.lease_expires_at < now),
        )
        .with_for_update(skip_locked=True)
    ).all()
    for item in expired:
        domain = db.get(Domain, item.domain_id) if item.domain_id else None
        db.add(
            ErrorLog(
                job_id=item.id,
                firm_id=item.firm_id,
                domain=domain.registrable_domain if domain else None,
                operation=item.job_type,
                error_category="worker_lease_expired",
                error_message="Worker lease expired; job returned to queue.",
                retry_count=item.attempts,
            )
        )
        item.status = "retryable"
        item.worker_id = None
        item.lease_expires_at = None
        item.next_retry_at = now
    db.flush()

    if state.mode != "running":
        db.commit()
        return None

    query = (
        select(CrawlJob)
        .where(
            CrawlJob.status.in_(["queued", "retryable"]),
            or_(CrawlJob.next_retry_at.is_(None), CrawlJob.next_retry_at <= now),
        )
        .order_by(CrawlJob.priority.desc(), CrawlJob.created_at.asc())
    )

    active_crawls = (
        db.scalar(
            select(func.count())
            .select_from(CrawlJob)
            .where(CrawlJob.status == "running", CrawlJob.job_type == "crawl")
        )
        or 0
    )
    if active_crawls >= settings.crawl_global_concurrency:
        query = query.where(CrawlJob.job_type != "crawl")

    # A website can be attached to more than one firm record. Serialize
    # by registrable website, not only by Domain row ID, so multiple workers
    # never bypass the site's shared request-delay and URL-queue coordination.
    active_registrable_domains = (
        select(Domain.registrable_domain)
        .join(CrawlJob, CrawlJob.domain_id == Domain.id)
        .where(
            CrawlJob.status == "running",
            CrawlJob.job_type == "crawl",
            CrawlJob.domain_id.is_not(None),
        )
    )
    candidate_registrable_domain = (
        select(Domain.registrable_domain)
        .where(Domain.id == CrawlJob.domain_id)
        .scalar_subquery()
    )
    query = query.where(
        or_(
            CrawlJob.job_type != "crawl",
            CrawlJob.domain_id.is_(None),
            ~candidate_registrable_domain.in_(active_registrable_domains),
        )
    )

    job = db.scalar(query.with_for_update(skip_locked=True).limit(1))
    if job is None:
        db.commit()
        return None

    job.status = "running"
    job.worker_id = worker_id
    job.attempts += 1
    job.started_at = job.started_at or now
    job.lease_expires_at = now + timedelta(seconds=settings.worker_lease_seconds)
    job.next_retry_at = None
    db.commit()
    db.refresh(job)
    return job

def complete_job(db:Session,job_id:int,worker_id:str)->None:
    job=db.get(CrawlJob,job_id)
    if job and job.worker_id==worker_id:
        job.status="completed"; job.completed_at=utcnow(); job.worker_id=None; job.lease_expires_at=None; job.last_error=None; db.commit()
def fail_job(db:Session,job:CrawlJob,worker_id:str,error:Exception,retryable:bool=True,retry_after_seconds:float|None=None)->None:
    current=db.get(CrawlJob,job.id)
    if not current or current.worker_id!=worker_id: return
    msg=f"{type(error).__name__}: {error}"[:2000]
    can_retry=retryable and current.attempts<settings.worker_max_attempts
    if can_retry:
        delay=max(30*2**max(0,current.attempts-1),retry_after_seconds or 0)
        current.status="retryable"; current.next_retry_at=utcnow()+timedelta(seconds=min(delay,3600))
    else: current.status="failed"; current.completed_at=utcnow(); current.next_retry_at=None
    current.worker_id=None; current.lease_expires_at=None; current.last_error=msg
    dom=db.get(Domain,current.domain_id) if current.domain_id else None
    db.add(ErrorLog(job_id=current.id,firm_id=current.firm_id,domain=dom.registrable_domain if dom else None,
        operation=current.job_type,error_category=getattr(error,"category",type(error).__name__.lower()),error_message=msg,retry_count=current.attempts))
    db.commit()
def retry_failed_jobs(db:Session)->int:
    rows=db.scalars(select(CrawlJob).where(CrawlJob.status=="failed")).all()
    for job in rows:
        job.status="queued"; job.attempts=0; job.next_retry_at=None; job.completed_at=None; job.last_error=None
    db.commit(); return len(rows)
