import csv, json, logging
from decimal import Decimal
from pathlib import Path
try: import ijson
except ImportError: ijson=None
from sqlalchemy import select
from app.config import settings
from app.models import Firm,SourceImport,SourceRecord,Attorney,Domain,CrawlJob,utcnow
from app.normalize import build_identity_key,normalize_name,normalize_address,normalize_phone,normalize_state,normalize_zip,normalize_url,registrable_domain
log=logging.getLogger(__name__)
ALIASES={"firm_name":("firm_name","name","law_firm","company","business_name"),"attorney_name":("attorney_name","attorney","lawyer_name","lawyer"),"street_address":("street_address","address","office_address"),"phone_number":("phone_number","phone","telephone"),"bar_number":("bar_number","bar_registration_number","registration_number"),"website":("website","website_url","url"),"source_url":("source_url","record_url","profile_url")}
def canonicalize(raw):
    lower={str(k).strip().casefold():v for k,v in raw.items()}; row=dict(raw)
    for key,aliases in ALIASES.items():
        for alias in aliases:
            if lower.get(alias.casefold()) not in (None,""): row[key]=lower[alias.casefold()]; break
    return row
def _safe(x):
    if isinstance(x,Decimal): return float(x)
    if isinstance(x,dict): return {str(k):_safe(v) for k,v in x.items()}
    if isinstance(x,list): return [_safe(v) for v in x]
    return x if isinstance(x,(str,int,float,bool,type(None))) else str(x)
def iter_dataset(path,fmt):
    if fmt=="csv":
        with open(path,encoding="utf-8-sig",newline="") as f:
            for row in csv.DictReader(f): yield canonicalize(dict(row))
    elif fmt=="json":
        with open(path,"rb") as f:
            first=f.read(1); f.seek(0)
            if first==b"[" and ijson:
                for row in ijson.items(f,"item"):
                    if isinstance(row,dict): yield canonicalize(row)
            elif first==b"[":
                for row in json.load(f):
                    if isinstance(row,dict): yield canonicalize(row)
            else:
                for line in f:
                    if line.strip():
                        row=json.loads(line)
                        if isinstance(row,dict): yield canonicalize(row)
    else: raise ValueError("Only CSV and JSON imports are supported")
def enqueue(db,key,job_type,firm_id=None,domain_id=None,source_import_id=None,priority=0):
    old=db.scalar(select(CrawlJob).where(CrawlJob.dedupe_key==key))
    if old:
        if old.status in {"failed","cancelled"}:
            old.status="queued"; old.attempts=0; old.next_retry_at=None; old.last_error=None
        return
    db.add(CrawlJob(dedupe_key=key,job_type=job_type,firm_id=firm_id,domain_id=domain_id,
        source_import_id=source_import_id,status="queued",priority=priority))
def create_import(db,filename,fmt,source_name,path):
    item=SourceImport(file_name=filename,file_format=fmt,source_name=source_name,file_path=path,status="queued")
    db.add(item); db.flush(); enqueue(db,f"import:{item.id}","import",source_import_id=item.id,priority=50)
    db.commit(); db.refresh(item); return item
def process_import(db,import_id):
    imp=db.get(SourceImport,import_id)
    if not imp: raise ValueError("Import not found")
    if imp.status=="completed": return {"processed":imp.processed_records,"inserted_firms":imp.inserted_firms}
    checkpoint=imp.processed_records or 0
    processed=checkpoint; inserted=imp.inserted_firms or 0; imp.status="processing"; db.commit()
    try:
        batch=[]; last_row=checkpoint
        for rowno,record in enumerate(iter_dataset(imp.file_path,imp.file_format),start=1):
            if rowno<=checkpoint: continue
            batch.append((rowno,record)); last_row=rowno
            if len(batch)>=settings.import_batch_size:
                a,b=_persist_batch(db,imp,batch); inserted+=b
                processed=last_row; imp.processed_records=processed; imp.inserted_firms=inserted; db.commit(); batch=[]
        if batch:
            _,b=_persist_batch(db,imp,batch); inserted+=b
            processed=last_row; imp.processed_records=processed; imp.inserted_firms=inserted
        imp.total_records=processed; imp.status="completed"; imp.completed_at=utcnow(); db.commit()
        return {"processed":processed,"inserted_firms":inserted}
    except Exception as exc:
        db.rollback(); current=db.get(SourceImport,import_id)
        if current: current.status="failed"; current.error_message=str(exc)[:2000]; db.commit()
        raise
def _persist_batch(db,imp,batch):
    valid=inserted=0
    for rowno,raw in batch:
        row=canonicalize(raw); name=str(row.get("firm_name") or "").strip()
        if not name: continue
        valid+=1
        identity=build_identity_key(row,rowno,imp.id)
        firm=db.scalar(select(Firm).where(Firm.identity_key==identity))
        if firm is None:
            firm=Firm(name=name,normalized_name=normalize_name(name),identity_key=identity,
                city=str(row.get("city") or "").strip() or None,state=normalize_state(row.get("state")),
                address=str(row.get("street_address") or "").strip() or None,
                normalized_address=normalize_address(row.get("street_address")),zip_code=normalize_zip(row.get("zip_code")),
                phone=str(row.get("phone_number") or "").strip() or None,normalized_phone=normalize_phone(row.get("phone_number")),
                website_url=normalize_url(row.get("website")))
            db.add(firm); db.flush(); inserted+=1
        else:
            firm.website_url=firm.website_url or normalize_url(row.get("website"))
            firm.phone=firm.phone or (str(row.get("phone_number") or "").strip() or None)
            firm.address=firm.address or (str(row.get("street_address") or "").strip() or None)
        source=SourceRecord(firm_id=firm.id,source_import_id=imp.id,row_number=rowno,
            source_name=str(row.get("source_name") or imp.source_name),source_url=row.get("source_url"),raw_record=_safe(row))
        db.add(source); db.flush()
        attorney=str(row.get("attorney_name") or "").strip()
        if attorney and not db.scalar(select(Attorney.id).where(Attorney.firm_id==firm.id,Attorney.name==attorney)):
            db.add(Attorney(firm_id=firm.id,name=attorney,bar_number=row.get("bar_number"),
                state=normalize_state(row.get("state")),source_record_id=source.id))
        website=normalize_url(row.get("website"))
        if website:
            dn=registrable_domain(website); dom=db.scalar(select(Domain).where(Domain.firm_id==firm.id,Domain.registrable_domain==dn))
            if not dom:
                dom=Domain(firm_id=firm.id,domain=dn,registrable_domain=dn,website_url=website,
                    discovery_source="user_supplied",confidence_score=100,verification_status="verified",
                    verification_evidence={"reason":"Website explicitly supplied in source record"})
                db.add(dom); db.flush(); enqueue(db,f"crawl:{dom.id}","crawl",firm_id=firm.id,domain_id=dom.id,priority=100)
        elif not db.scalar(select(Domain.id).where(Domain.firm_id==firm.id,Domain.verification_status=="verified")):
            enqueue(db,f"discover:{firm.id}","discover",firm_id=firm.id,priority=20)
    db.flush()
    return valid,inserted
