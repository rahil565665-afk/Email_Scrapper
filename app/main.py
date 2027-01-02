import csv, hashlib, hmac, io, json, logging, os, time, uuid
from datetime import timedelta
from pathlib import Path
from typing import Annotated
from fastapi import FastAPI, Depends, File, Form, Header, HTTPException, UploadFile, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session
from app.config import settings
from app.db import SessionLocal, get_db
from app.ingestion import create_import, enqueue
from app.nys_data import (
    NYS_DATASET_LANDING_URL,
    NYS_OSM_PBF_URL,
    NYS_SOURCE_NAME,
    is_nys_registration_header,
)
from app.jobs import pipeline_mode, set_pipeline_mode, retry_failed_jobs
from app.models import (Firm, Domain, DomainCandidate, CrawlJob, Email, EmailObservation,
                        SuppressionEntry, SourceImport, ErrorLog, WorkerHeartbeat, AuditEvent, utcnow)
from app.normalize import normalize_url, registrable_domain
from app.extraction import NON_BUSINESS_EMAIL_DOMAINS

logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"))
log=logging.getLogger("email_scrapper.api")
app=FastAPI(title="Law Firm Email Discovery",version="0.1.0")
IMPORT_DIR=Path(settings.import_dir); IMPORT_DIR.mkdir(parents=True,exist_ok=True)

def _session_signature(expires_at:int)->str:
    secret=settings.dashboard_session_secret or settings.dashboard_password
    if not secret: return ""
    payload=f"law-firm-email-discovery:{expires_at}".encode()
    return hmac.new(secret.encode(),payload,hashlib.sha256).hexdigest()

def _valid_session(value:str|None)->bool:
    if not value or "." not in value: return False
    try:
        expires_raw,signature=value.split(".",1)
        expires_at=int(expires_raw)
    except (ValueError,TypeError):
        return False
    if expires_at < int(time.time()) or expires_at > int(time.time())+settings.dashboard_session_seconds+60:
        return False
    expected=_session_signature(expires_at)
    return bool(expected) and hmac.compare_digest(signature,expected)

def require_admin(request:Request,token:Annotated[str|None,Header(alias="X-Admin-Token")]=None):
    # Browser users authenticate once and receive an HTTP-only signed session cookie.
    if _valid_session(request.cookies.get("lfd_session")):
        return True
    # Header authentication remains available for local scripts and compatibility.
    if settings.admin_api_token and token and hmac.compare_digest(token,settings.admin_api_token):
        return True
    if settings.environment=="production":
        raise HTTPException(401,"Authentication required")
    if settings.admin_api_token and token!=settings.admin_api_token:
        raise HTTPException(401,"Invalid admin token")
    return True

class LoginRequest(BaseModel):
    password:str=Field(min_length=1,max_length=256)

@app.post("/api/auth/login")
def login(payload:LoginRequest,request:Request,response:Response):
    expected=settings.dashboard_password or settings.admin_api_token
    if not expected or not settings.dashboard_session_secret:
        raise HTTPException(503,"Dashboard password/session secret is not configured")
    if not hmac.compare_digest(payload.password,expected):
        raise HTTPException(401,"Incorrect password")
    expires_at=int(time.time())+settings.dashboard_session_seconds
    response.set_cookie("lfd_session",f"{expires_at}.{_session_signature(expires_at)}",
        max_age=settings.dashboard_session_seconds,httponly=True,
        secure=settings.environment=="production" and request.url.scheme.casefold()=="https",samesite="lax",path="/")
    return {"authenticated":True,"expires_at":expires_at}

@app.get("/api/auth/me",dependencies=[Depends(require_admin)])
def auth_me():
    return {"authenticated":True,"session_seconds":settings.dashboard_session_seconds}

@app.post("/api/auth/logout")
def logout(response:Response,request:Request):
    response.delete_cookie("lfd_session",path="/",httponly=True,
        secure=settings.environment=="production" and request.url.scheme.casefold()=="https",samesite="lax")
    return {"authenticated":False}

class DomainAssignment(BaseModel):
    website_url:str
    approve:bool=True
class SuppressionRequest(BaseModel):
    email:str
    reason:str=Field(default="operator request",max_length=500)

def _is_serverless_runtime() -> bool:
    # Vercel Functions have ephemeral local filesystems and do not run the
    # repository's long-lived worker container.
    return os.getenv("VERCEL", "").strip() == "1" or bool(os.getenv("VERCEL_URL"))


def _shared_import_storage_available() -> bool:
    if _is_serverless_runtime() or not settings.import_storage_shared:
        return False
    try:
        return IMPORT_DIR.is_dir() and os.access(IMPORT_DIR, os.W_OK)
    except OSError:
        return False


def _runtime_readiness(db: Session) -> dict:
    database_connected = False
    database_engine = "unavailable"
    worker_connected = False
    try:
        database_engine = db.get_bind().dialect.name
        db.execute(select(1))
        database_connected = True
    except Exception:
        db.rollback()

    if database_connected:
        try:
            heartbeat_cutoff = utcnow() - timedelta(seconds=120)
            worker_connected = db.scalar(
                select(WorkerHeartbeat.worker_id)
                .where(WorkerHeartbeat.last_seen_at >= heartbeat_cutoff)
                .order_by(WorkerHeartbeat.last_seen_at.desc())
                .limit(1)
            ) is not None
        except Exception:
            db.rollback()
            worker_connected = False

    database_configured = database_connected and database_engine == "postgresql"
    storage_configured = _shared_import_storage_available()
    imports_supported = database_configured and storage_configured and worker_connected
    return {
        "database_connected": database_connected,
        "database_engine": database_engine,
        "database_configured": database_configured,
        "storage_configured": storage_configured,
        "worker_connected": worker_connected,
        "imports_supported": imports_supported,
        "serverless": _is_serverless_runtime(),
    }


@app.get("/health")
def health(db:Session=Depends(get_db)):
    readiness = _runtime_readiness(db)
    healthy = (
        readiness["database_connected"]
        and readiness["database_configured"]
        and readiness["storage_configured"]
    )
    payload = {
        "status": "ok" if healthy else "degraded",
        "database": "ok" if readiness["database_connected"] else "unavailable",
        "database_engine": readiness["database_engine"],
        "persistent_database": readiness["database_configured"],
        "shared_import_storage": readiness["storage_configured"],
        "worker_connected": readiness["worker_connected"],
    }
    return JSONResponse(payload, status_code=200 if healthy else 503)


@app.get("/api/system/status")
def system_status(db:Session=Depends(get_db)):
    readiness = _runtime_readiness(db)
    return {
        "api": "online",
        **readiness,
        "worker_mode": "serverless-dashboard-only" if readiness["serverless"] else "docker-compose",
        "environment": settings.environment,
    }


def _require_import_pipeline(db: Session) -> None:
    readiness = _runtime_readiness(db)
    missing = []
    if not readiness["database_configured"]:
        missing.append("a reachable persistent PostgreSQL database")
    if not readiness["storage_configured"]:
        missing.append("shared persistent import storage mounted by both API and workers")
    if not readiness["worker_connected"]:
        missing.append("at least one live crawler worker heartbeat")
    if missing:
        raise HTTPException(
            status_code=503,
            detail="Import processing is unavailable: configure " + "; ".join(missing) + ".",
        )

@app.get("/")
def dashboard():
    path=Path(__file__).resolve().parent.parent/"dashboard"/"index.html"
    return FileResponse(path)

@app.post("/api/imports",dependencies=[Depends(require_admin)])
async def upload_import(file:UploadFile=File(...),source_name:str=Form("user_upload"),db:Session=Depends(get_db)):
    _require_import_pipeline(db)
    suffix=Path(file.filename or "").suffix.lower()
    fmt="csv" if suffix==".csv" else "json" if suffix in {".json",".jsonl",".ndjson"} else None
    if not fmt: raise HTTPException(400,"Upload a .csv, .json, .jsonl or .ndjson file")
    target=IMPORT_DIR/f"{uuid.uuid4().hex}{suffix}"
    size=0
    import_creation_started = False
    try:
        with target.open("wb") as out:
            while chunk:=await file.read(1024*1024):
                size+=len(chunk)
                if size>settings.max_import_bytes: raise HTTPException(413,"Import file exceeds configured size limit")
                out.write(chunk)
        if not size: raise HTTPException(400,"Import file is empty")
        detected_nys_source = False
        if fmt == "csv":
            with target.open("r", encoding="utf-8-sig", newline="") as source:
                header = next(csv.reader(source), [])
            detected_nys_source = is_nys_registration_header(header)
        effective_source_name = NYS_SOURCE_NAME if detected_nys_source else source_name
        # create_import commits the durable file reference and queue row. After
        # that point, preserve the file even if a later audit write fails.
        import_creation_started = True
        row=create_import(db,file.filename or target.name,fmt,effective_source_name,target.as_posix())
        db.add(AuditEvent(
            event_type="import_uploaded",
            entity_id=str(row.id),
            details={
                "filename": file.filename,
                "bytes": size,
                "source_name": effective_source_name,
                "nys_format_detected": detected_nys_source,
            },
        ))
        db.commit()
        return {
            "id": row.id,
            "filename": row.file_name,
            "status": row.status,
            "bytes": size,
            "source_name": effective_source_name,
            "nys_format_detected": detected_nys_source,
        }
    except Exception:
        if not import_creation_started:
            target.unlink(missing_ok=True)
        raise

@app.post("/api/sources/new-york",dependencies=[Depends(require_admin)])
def start_new_york_public_data_import(db:Session=Depends(get_db)):
    """Seed firm records from the official NYS attorney roll, then match OSM websites."""
    _require_import_pipeline(db)

    active_statuses = ("downloading", "queued", "processing", "enriching")
    active_import = db.scalar(
        select(SourceImport)
        .where(SourceImport.source_name == NYS_SOURCE_NAME, SourceImport.status.in_(active_statuses))
        .order_by(SourceImport.id.desc())
        .limit(1)
    )
    if active_import:
        raise HTTPException(
            409,
            f"New York public-data import {active_import.id} is already {active_import.status}.",
        )

    active_job = db.scalar(
        select(CrawlJob.id)
        .join(SourceImport, CrawlJob.source_import_id == SourceImport.id)
        .where(
            SourceImport.source_name == NYS_SOURCE_NAME,
            CrawlJob.job_type.in_(("nys_download", "import", "nys_osm_enrich")),
            CrawlJob.status.in_(("queued", "running", "retryable")),
        )
        .limit(1)
    )
    if active_job:
        raise HTTPException(409, "A New York public-data job is already queued or running.")

    file_path = IMPORT_DIR / f"nys_attorney_registrations_{uuid.uuid4().hex}.csv"
    source_import = SourceImport(
        source_name=NYS_SOURCE_NAME,
        file_name="NYS Attorney Registrations — New York offices.csv",
        file_path=file_path.as_posix(),
        file_format="csv",
        status="downloading",
    )
    db.add(source_import)
    db.flush()
    enqueue(
        db,
        f"nys-download:{source_import.id}",
        "nys_download",
        source_import_id=source_import.id,
        priority=100,
    )
    db.add(
        AuditEvent(
            event_type="nys_public_data_import_started",
            entity_id=str(source_import.id),
            details={
                "dataset_id": "eqw2-r5nb",
                "dataset_url": NYS_DATASET_LANDING_URL,
                "osm_pbf_url": settings.nys_osm_pbf_url or NYS_OSM_PBF_URL,
                "scope": "records with a named company and New York office address",
            },
        )
    )
    db.commit()
    db.refresh(source_import)
    return {
        "import_id": source_import.id,
        "status": source_import.status,
        "dataset": "NYS Attorney Registrations",
        "dataset_url": NYS_DATASET_LANDING_URL,
        "osm_source_url": settings.nys_osm_pbf_url or NYS_OSM_PBF_URL,
        "message": (
            "The official attorney-registration CSV is queued for download. "
            "After firms are grouped, the worker downloads the New York OSM extract, "
            "matches official websites, and queues verified sites for crawling."
        ),
    }


@app.get("/api/stats",dependencies=[Depends(require_admin)])
def stats(db:Session=Depends(get_db)):
    count=lambda model: db.scalar(select(func.count()).select_from(model)) or 0
    grouped=dict(db.execute(select(CrawlJob.status,func.count()).group_by(CrawlJob.status)).all())
    return {
        "source_imports":count(SourceImport),"firms":count(Firm),"domains":count(Domain),
        "verified_domains":db.scalar(select(func.count()).select_from(Domain).where(Domain.verification_status=="verified")) or 0,
        "pending_candidates":db.scalar(select(func.count()).select_from(DomainCandidate).where(DomainCandidate.review_status=="pending")) or 0,
        "auto_skipped_candidates":db.scalar(select(func.count()).select_from(DomainCandidate).where(DomainCandidate.review_status=="auto_skipped")) or 0,
        "crawled_domains":db.scalar(select(func.count(func.distinct(Domain.id))).join(CrawlJob, CrawlJob.domain_id==Domain.id).where(CrawlJob.status=="completed",CrawlJob.job_type=="crawl")) or 0,
        "emails":db.scalar(
            select(func.count()).select_from(_email_observation_statement().subquery())
        ) or 0,
        "observations":count(EmailObservation),"suppressed":count(SuppressionEntry),
        "jobs":grouped,"failed_jobs":grouped.get("failed",0),"pipeline_mode":pipeline_mode(db)
    }

@app.post("/api/pipeline/{action}",dependencies=[Depends(require_admin)])
def pipeline(action:str,db:Session=Depends(get_db)):
    modes={"start":"running","resume":"running","pause":"paused","stop":"stopped"}
    if action not in modes: raise HTTPException(404,"Unknown pipeline action")
    set_pipeline_mode(db,modes[action])
    db.add(AuditEvent(event_type=f"pipeline_{action}",details={})); db.commit()
    return {"mode":modes[action]}

@app.post("/api/jobs/retry-failed",dependencies=[Depends(require_admin)])
def retry_jobs(db:Session=Depends(get_db)):
    return {"retried":retry_failed_jobs(db)}

@app.get("/api/firms",dependencies=[Depends(require_admin)])
def firms(q:str="",state:str|None=None,limit:int=100,offset:int=0,db:Session=Depends(get_db)):
    limit=max(1,min(limit,500))
    stmt=select(Firm)
    if q: stmt=stmt.where(Firm.name.ilike(f"%{q[:100]}%"))
    if state: stmt=stmt.where(Firm.state==state.upper())
    rows=db.scalars(stmt.order_by(Firm.name).offset(max(offset,0)).limit(limit)).all()
    return [{"id":x.id,"name":x.name,"city":x.city,"state":x.state,"phone":x.phone,"website":x.website_url} for x in rows]

@app.get("/api/domain-candidates",dependencies=[Depends(require_admin)])
def domain_candidates(status:str="pending",limit:int=200,db:Session=Depends(get_db)):
    rows=db.execute(select(DomainCandidate,Firm.name).join(Firm,Firm.id==DomainCandidate.firm_id)
                    .where(DomainCandidate.review_status==status).order_by(DomainCandidate.confidence_score.desc()).limit(min(limit,500))).all()
    return [{"id":c.id,"firm_id":c.firm_id,"firm":name,"url":c.candidate_url,"source":c.source,
             "score":c.confidence_score,"evidence":c.evidence,"status":c.review_status} for c,name in rows]

@app.post("/api/firms/{firm_id}/domain",dependencies=[Depends(require_admin)])
def assign_domain(firm_id:int,payload:DomainAssignment,db:Session=Depends(get_db)):
    firm=db.get(Firm,firm_id)
    if not firm: raise HTTPException(404,"Firm not found")
    url=normalize_url(payload.website_url)
    if not url: raise HTTPException(400,"Enter a valid http(s) URL")
    domain_name=registrable_domain(url)
    if not payload.approve: return {"accepted":False}
    row=db.scalar(select(Domain).where(Domain.firm_id==firm_id,Domain.registrable_domain==domain_name))
    if not row:
        row=Domain(firm_id=firm_id,domain=domain_name,registrable_domain=domain_name,website_url=url,
                   discovery_source="manual",confidence_score=100,verification_status="verified",
                   verification_evidence={"manual_review":True})
        db.add(row); db.flush()
        from app.ingestion import enqueue
        enqueue(db,f"crawl:{row.id}","crawl",firm_id=firm.id,domain_id=row.id,priority=100)
    db.add(AuditEvent(event_type="domain_manually_assigned",entity_id=str(firm_id),details={"domain":domain_name}))
    db.commit()
    return {"accepted":True,"domain":domain_name}

@app.post("/api/domain-candidates/{candidate_id}/review",dependencies=[Depends(require_admin)])
def review_candidate(candidate_id:int,decision:str,db:Session=Depends(get_db)):
    row=db.get(DomainCandidate,candidate_id)
    if not row: raise HTTPException(404,"Candidate not found")
    if decision not in {"accept","reject"}: raise HTTPException(400,"decision must be accept or reject")
    if decision == "accept":
        firm=db.get(Firm,row.firm_id)
        url=normalize_url(row.candidate_url)
        if not url: raise HTTPException(400,"Candidate does not contain a valid website URL")
        dn=registrable_domain(url)
        domain=db.scalar(select(Domain).where(
            Domain.firm_id==firm.id,
            Domain.registrable_domain==dn,
        ))
        if domain is None:
            domain=Domain(firm_id=firm.id,domain=dn,registrable_domain=dn,website_url=url,
                          discovery_source=row.source,confidence_score=row.confidence_score,
                          verification_status="verified",verification_evidence=row.evidence)
            db.add(domain); db.flush()
        else:
            # A stronger match may already have created this same domain while
            # the older candidate remained in the manual-review queue.
            domain.verification_status="verified"
            domain.verification_evidence=row.evidence or domain.verification_evidence
        row.review_status="accepted"
        row.reviewed_at=utcnow()
        from app.ingestion import enqueue
        enqueue(db,f"crawl:{domain.id}","crawl",firm_id=firm.id,domain_id=domain.id,priority=100)
    else:
        row.review_status="rejected"
        row.reviewed_at=utcnow()
    db.commit(); return {"status":row.review_status}

def _email_observation_statement():
    """Return at most one MX-verified contact address per registrable website."""
    blocked_domain_filters = []
    for blocked_domain in NON_BUSINESS_EMAIL_DOMAINS:
        blocked_domain_filters.extend(
            (
                ~Email.normalized_email.like(f"%@{blocked_domain}"),
                ~Email.normalized_email.like(f"%@%.{blocked_domain}"),
            )
        )

    # Remove suppressed addresses before ranking; otherwise a suppressed
    # first-choice contact could hide a different eligible address for the site.
    eligible_email_filters = [
        Email.syntax_status == "valid",
        Email.dns_status == "resolved",
        Email.mx_status == "mx_found",
        ~Email.normalized_email.in_(select(SuppressionEntry.normalized_email)),
        *blocked_domain_filters,
    ]
    category_priority = case(
        (EmailObservation.email_category == "general_business", 0),
        (EmailObservation.email_category == "client_intake", 1),
        (EmailObservation.email_category == "unclassified", 2),
        (EmailObservation.email_category == "departmental", 3),
        (EmailObservation.email_category == "named_professional", 4),
        else_=5,
    )
    extraction_priority = case(
        (EmailObservation.extraction_method == "mailto", 0),
        (EmailObservation.extraction_method == "cloudflare_obfuscation", 1),
        (EmailObservation.extraction_method == "json_ld", 2),
        else_=3,
    )
    ranked_observations = (
        select(
            EmailObservation.id.label("observation_id"),
            func.row_number()
            .over(
                partition_by=Domain.registrable_domain,
                order_by=(
                    category_priority,
                    EmailObservation.confidence_score.desc(),
                    extraction_priority,
                    EmailObservation.first_seen.asc(),
                    Email.normalized_email.asc(),
                    EmailObservation.id.asc(),
                ),
            )
            .label("observation_rank"),
        )
        .join(Email, Email.id == EmailObservation.email_id)
        .join(Domain, Domain.id == EmailObservation.domain_id)
        .where(*eligible_email_filters)
        .subquery()
    )
    return (
        select(Email, EmailObservation, Firm, Domain)
        .join(EmailObservation, EmailObservation.email_id == Email.id)
        .join(ranked_observations, ranked_observations.c.observation_id == EmailObservation.id)
        .join(Firm, Firm.id == EmailObservation.firm_id)
        .join(Domain, Domain.id == EmailObservation.domain_id)
        .where(ranked_observations.c.observation_rank == 1)
    )


@app.get("/api/emails",dependencies=[Depends(require_admin)])
def emails(q:str="",state:str|None=None,limit:int=100,offset:int=0,db:Session=Depends(get_db)):
    stmt=_email_observation_statement()
    stmt=stmt.where(~Email.normalized_email.in_(select(SuppressionEntry.normalized_email)))
    if q: stmt=stmt.where(Email.normalized_email.ilike(f"%{q[:100]}%"))
    if state: stmt=stmt.where(Firm.state==state.upper())
    rows=db.execute(stmt.order_by(Email.normalized_email,Firm.name).offset(max(offset,0)).limit(min(max(limit,1),500))).all()
    return [{"email":e.normalized_email,"firm":f.name,"website":d.website_url,"domain":d.registrable_domain,
             "city":f.city,"state":f.state,"phone":f.phone,"category":o.email_category,
             "syntax_status":e.syntax_status,"mx_status":e.mx_status,"source_url":o.source_url,
             "extraction_date":o.first_seen.isoformat(),"confidence":o.confidence_score} for e,o,f,d in rows]

def _csv_safe_cell(value):
    """Prevent spreadsheet formula execution while preserving ordinary values."""
    if isinstance(value, str) and value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@app.get("/api/export.csv",dependencies=[Depends(require_admin)])
def export_csv(state:str|None=None):
    def rows():
        # FastAPI 0.115 closes request-scoped yield dependencies before a
        # StreamingResponse body is consumed. Own this session inside the
        # generator so the export remains valid for the full download.
        db = SessionLocal()
        try:
            yield [
                "firm_name", "email", "website", "domain", "city", "state", "phone",
                "email_category", "syntax_status", "mx_status", "source_url",
                "extraction_date", "confidence_score",
            ]
            stmt = _email_observation_statement()
            stmt = stmt.where(~Email.normalized_email.in_(select(SuppressionEntry.normalized_email)))
            if state:
                stmt = stmt.where(Firm.state == state.upper())
            stmt = stmt.order_by(Firm.name, Email.normalized_email)
            result = db.execute(stmt.execution_options(stream_results=True))
            for email, observation, firm, domain in result.yield_per(1000):
                yield [
                    firm.name, email.normalized_email, domain.website_url,
                    domain.registrable_domain, firm.city, firm.state, firm.phone,
                    observation.email_category, email.syntax_status, email.mx_status,
                    observation.source_url, observation.first_seen.isoformat(),
                    observation.confidence_score,
                ]
        finally:
            db.close()

    def stream():
        buf = io.StringIO()
        writer = csv.writer(buf)
        for row in rows():
            writer.writerow([_csv_safe_cell(value) for value in row])
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)

    return StreamingResponse(
        stream(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=law_firm_emails.csv"},
    )


@app.post("/api/suppressions",dependencies=[Depends(require_admin)])
def suppress(payload:SuppressionRequest,db:Session=Depends(get_db)):
    email=payload.email.strip().casefold()
    if "@" not in email: raise HTTPException(400,"Enter an email address")
    old=db.scalar(select(SuppressionEntry).where(SuppressionEntry.normalized_email==email))
    if not old: db.add(SuppressionEntry(normalized_email=email,reason=payload.reason))
    db.add(AuditEvent(event_type="email_suppressed",entity_id=email,details={"reason":payload.reason})); db.commit()
    return {"suppressed":email}

@app.get("/api/workers",dependencies=[Depends(require_admin)])
def workers(db:Session=Depends(get_db)):
    return [{"worker_id":w.worker_id,"last_seen_at":w.last_seen_at.isoformat(),"job_id":w.current_job_id,"hostname":w.hostname}
            for w in db.scalars(select(WorkerHeartbeat).order_by(WorkerHeartbeat.last_seen_at.desc()).limit(200)).all()]

@app.get("/api/errors",dependencies=[Depends(require_admin)])
def errors(limit:int=100,db:Session=Depends(get_db)):
    return [{"timestamp":e.timestamp.isoformat(),"job_id":e.job_id,"firm_id":e.firm_id,"domain":e.domain,
             "operation":e.operation,"category":e.error_category,"message":e.error_message,"retry_count":e.retry_count}
            for e in db.scalars(select(ErrorLog).order_by(ErrorLog.timestamp.desc()).limit(min(limit,500))).all()]

@app.delete("/api/firms/{firm_id}",dependencies=[Depends(require_admin)])
def delete_firm(firm_id:int,db:Session=Depends(get_db)):
    firm=db.get(Firm,firm_id)
    if not firm: raise HTTPException(404,"Firm not found")
    db.add(AuditEvent(event_type="firm_deleted",entity_id=str(firm_id),details={"name":firm.name}))
    db.delete(firm); db.commit(); return {"deleted":firm_id}
