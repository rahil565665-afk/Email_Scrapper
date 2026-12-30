from datetime import datetime, timezone
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

def utcnow():
    return datetime.now(timezone.utc)

class Base(DeclarativeBase):
    pass

class SourceImport(Base):
    __tablename__ = "source_imports"
    id: Mapped[int] = mapped_column(primary_key=True)
    source_name: Mapped[str] = mapped_column(String(200), default="user_upload")
    file_name: Mapped[str] = mapped_column(String(500))
    file_path: Mapped[str] = mapped_column(String(1000))
    file_format: Mapped[str] = mapped_column(String(20))
    total_records: Mapped[int] = mapped_column(Integer, default=0)
    processed_records: Mapped[int] = mapped_column(Integer, default=0)
    inserted_firms: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

class Firm(Base):
    __tablename__ = "firms"
    __table_args__ = (UniqueConstraint("identity_key", name="uq_firms_identity_key"), Index("ix_firms_state_city","state","city"))
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(500))
    normalized_name: Mapped[str] = mapped_column(String(500), index=True)
    identity_key: Mapped[str] = mapped_column(String(1000))
    city: Mapped[str | None] = mapped_column(String(200), nullable=True)
    state: Mapped[str | None] = mapped_column(String(40), nullable=True)
    address: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    normalized_address: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    zip_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    normalized_phone: Mapped[str | None] = mapped_column(String(30), nullable=True)
    website_url: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

class SourceRecord(Base):
    __tablename__ = "source_records"
    __table_args__ = (UniqueConstraint("source_import_id","row_number",name="uq_source_record_import_row"), Index("ix_source_records_firm","firm_id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id",ondelete="CASCADE"), index=True)
    source_import_id: Mapped[int | None] = mapped_column(ForeignKey("source_imports.id",ondelete="SET NULL"), nullable=True)
    row_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_url: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    raw_record: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class Attorney(Base):
    __tablename__ = "attorneys"
    __table_args__ = (Index("ix_attorney_bar_state","bar_number","state"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id",ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(300))
    bar_number: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state: Mapped[str | None] = mapped_column(String(40), nullable=True)
    source_record_id: Mapped[int | None] = mapped_column(ForeignKey("source_records.id",ondelete="SET NULL"), nullable=True)

class Domain(Base):
    __tablename__ = "domains"
    __table_args__ = (UniqueConstraint("firm_id","registrable_domain",name="uq_domain_firm_registrable"), Index("ix_domains_status","verification_status"))
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id",ondelete="CASCADE"), index=True)
    domain: Mapped[str] = mapped_column(String(255), index=True)
    registrable_domain: Mapped[str] = mapped_column(String(255), index=True)
    website_url: Mapped[str] = mapped_column(String(2000))
    discovery_source: Mapped[str] = mapped_column(String(100))
    confidence_score: Mapped[float] = mapped_column(Float, default=100)
    verification_status: Mapped[str] = mapped_column(String(30), default="verified", index=True)
    verification_evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    last_crawled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class DomainCandidate(Base):
    __tablename__ = "domain_candidates"
    __table_args__ = (UniqueConstraint("firm_id","candidate_url",name="uq_domain_candidate_firm_url"), Index("ix_candidates_review","review_status","confidence_score"))
    id: Mapped[int] = mapped_column(primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id",ondelete="CASCADE"), index=True)
    candidate_url: Mapped[str] = mapped_column(String(2000))
    source: Mapped[str] = mapped_column(String(100))
    confidence_score: Mapped[float] = mapped_column(Float)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    review_status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class CrawlJob(Base):
    __tablename__ = "crawl_jobs"
    __table_args__ = (UniqueConstraint("dedupe_key",name="uq_crawl_jobs_dedupe"), Index("ix_crawl_jobs_claim","status","next_retry_at","priority","created_at"), Index("ix_crawl_jobs_lease","status","lease_expires_at"))
    id: Mapped[int] = mapped_column(primary_key=True)
    job_type: Mapped[str] = mapped_column(String(30), default="crawl")
    dedupe_key: Mapped[str] = mapped_column(String(255))
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id",ondelete="CASCADE"),nullable=True,index=True)
    domain_id: Mapped[int | None] = mapped_column(ForeignKey("domains.id",ondelete="CASCADE"),nullable=True,index=True)
    source_import_id: Mapped[int | None] = mapped_column(ForeignKey("source_imports.id",ondelete="CASCADE"),nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    worker_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class CrawlUrl(Base):
    __tablename__ = "crawl_urls"
    __table_args__ = (UniqueConstraint("domain_id","url",name="uq_crawl_url_domain_url"), Index("ix_crawl_url_queue","domain_id","status","priority"))
    id: Mapped[int] = mapped_column(primary_key=True)
    domain_id: Mapped[int] = mapped_column(ForeignKey("domains.id",ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(String(2000))
    depth: Mapped[int] = mapped_column(Integer, default=0)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(30), default="queued", index=True)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

class CrawledPage(Base):
    __tablename__ = "crawled_pages"
    __table_args__ = (UniqueConstraint("domain_id","url",name="uq_crawled_page_domain_url"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    domain_id: Mapped[int] = mapped_column(ForeignKey("domains.id",ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(String(2000))
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(200), nullable=True)
    crawl_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    processing_status: Mapped[str] = mapped_column(String(30), default="processed")

class Email(Base):
    __tablename__ = "emails"
    __table_args__ = (Index("ix_emails_status","syntax_status","mx_status"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    normalized_email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    syntax_status: Mapped[str] = mapped_column(String(30), default="unknown")
    dns_status: Mapped[str] = mapped_column(String(30), default="unknown")
    mx_status: Mapped[str] = mapped_column(String(30), default="unknown")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

class EmailObservation(Base):
    __tablename__ = "email_observations"
    __table_args__ = (UniqueConstraint("email_id","page_id",name="uq_email_observation_page"), Index("ix_email_obs_firm","firm_id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    email_id: Mapped[int] = mapped_column(ForeignKey("emails.id",ondelete="CASCADE"), index=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id",ondelete="CASCADE"), index=True)
    domain_id: Mapped[int] = mapped_column(ForeignKey("domains.id",ondelete="CASCADE"), index=True)
    page_id: Mapped[int] = mapped_column(ForeignKey("crawled_pages.id",ondelete="CASCADE"), index=True)
    source_url: Mapped[str] = mapped_column(String(2000))
    original_representation: Mapped[str] = mapped_column(String(500))
    extraction_method: Mapped[str] = mapped_column(String(50))
    context_snippet: Mapped[str | None] = mapped_column(Text, nullable=True)
    confidence_score: Mapped[float] = mapped_column(Float, default=.9)
    email_category: Mapped[str] = mapped_column(String(50), default="unclassified")
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class SuppressionEntry(Base):
    __tablename__ = "suppression_entries"
    id: Mapped[int] = mapped_column(primary_key=True)
    normalized_email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    reason: Mapped[str] = mapped_column(String(500), default="operator request")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_type: Mapped[str] = mapped_column(String(100), index=True)
    entity_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class ErrorLog(Base):
    __tablename__ = "error_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    firm_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    domain: Mapped[str | None] = mapped_column(String(255), nullable=True)
    operation: Mapped[str] = mapped_column(String(100))
    error_category: Mapped[str] = mapped_column(String(100), index=True)
    error_message: Mapped[str] = mapped_column(Text)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)

class PipelineState(Base):
    __tablename__ = "pipeline_state"
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    mode: Mapped[str] = mapped_column(String(20), default="running")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class WorkerHeartbeat(Base):
    __tablename__ = "worker_heartbeats"
    worker_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    current_job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hostname: Mapped[str | None] = mapped_column(String(255), nullable=True)
