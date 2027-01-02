import csv, json, logging
from decimal import Decimal

try: import ijson
except ImportError: ijson=None
from sqlalchemy import func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from app.config import settings
from app.models import Firm,SourceImport,SourceRecord,Attorney,Domain,CrawlJob,utcnow
from app.normalize import build_identity_key,normalize_name,normalize_address,normalize_phone,normalize_state,normalize_zip,normalize_url,registrable_domain
from app.nys_data import NYS_SOURCE_NAME, build_nys_firm_identity_key, canonicalize_nys_record, is_nys_office_record
log=logging.getLogger(__name__)
ALIASES={"firm_name":("firm_name","name","law_firm","company","business_name"),"attorney_name":("attorney_name","attorney","lawyer_name","lawyer"),"street_address":("street_address","address","office_address"),"phone_number":("phone_number","phone","telephone"),"bar_number":("bar_number","bar_registration_number","registration_number"),"website":("website","website_url","website_domain","website domain","domain","domain_name","url"),"source_url":("source_url","record_url","profile_url")}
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
def iter_dataset(path, fmt):
    if fmt == "csv":
        with open(path, encoding="utf-8-sig", newline="") as source:
            for row in csv.DictReader(source):
                yield canonicalize(dict(row))
        return

    if fmt != "json":
        raise ValueError("Only CSV and JSON imports are supported")

    with open(path, "rb") as source:
        first_non_whitespace = None
        while byte := source.read(1):
            if not byte.isspace():
                first_non_whitespace = byte
                break
        source.seek(0)

        if first_non_whitespace == b"[":
            if ijson:
                for row in ijson.items(source, "item"):
                    if isinstance(row, dict):
                        yield canonicalize(row)
            else:
                for row in json.load(source):
                    if isinstance(row, dict):
                        yield canonicalize(row)
            return

        if first_non_whitespace == b"{":
            first_line = source.readline()
            try:
                first_record = json.loads(first_line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                # A multi-line single-object JSON document is not JSONL.
                source.seek(0)
                if ijson:
                    for row in ijson.items(source, ""):
                        if isinstance(row, dict):
                            yield canonicalize(row)
                else:
                    row = json.load(source)
                    if isinstance(row, dict):
                        yield canonicalize(row)
                    elif isinstance(row, list):
                        for item in row:
                            if isinstance(item, dict):
                                yield canonicalize(item)
                return

            if isinstance(first_record, dict):
                yield canonicalize(first_record)
                for line in source:
                    if line.strip():
                        row = json.loads(line)
                        if isinstance(row, dict):
                            yield canonicalize(row)
            elif isinstance(first_record, list):
                for row in first_record:
                    if isinstance(row, dict):
                        yield canonicalize(row)
            return

        # JSON Lines whose first record is not an object are still parsed
        # line-by-line; only dictionary records are valid source rows.
        for line in source:
            if line.strip():
                row = json.loads(line)
                if isinstance(row, dict):
                    yield canonicalize(row)

def enqueue(db,key,job_type,firm_id=None,domain_id=None,source_import_id=None,priority=0):
    old=db.scalar(select(CrawlJob).where(CrawlJob.dedupe_key==key))
    if old:
        if old.status in {"failed","cancelled"}:
            old.status="queued"; old.attempts=0; old.next_retry_at=None; old.last_error=None
        return
    db.add(CrawlJob(dedupe_key=key,job_type=job_type,firm_id=firm_id,domain_id=domain_id,
        source_import_id=source_import_id,status="queued",priority=priority))
    # SessionLocal disables autoflush. Flush this row so a second enqueue() call
    # for the same key in the same transaction sees it instead of inserting a
    # duplicate that fails the unique constraint at commit time.
    db.flush()
def create_import(db,filename,fmt,source_name,path):
    item=SourceImport(file_name=filename,file_format=fmt,source_name=source_name,file_path=path,status="queued")
    db.add(item); db.flush(); enqueue(db,f"import:{item.id}","import",source_import_id=item.id,priority=50)
    db.commit(); db.refresh(item); return item
def process_import(db,import_id):
    imp=db.get(SourceImport,import_id)
    if not imp: raise ValueError("Import not found")
    if imp.status=="completed":
        if imp.source_name == NYS_SOURCE_NAME:
            enqueue(db,f"nys-osm-enrich:{imp.id}","nys_osm_enrich",source_import_id=imp.id,priority=10)
            db.commit()
        return {"processed":imp.processed_records,"inserted_firms":imp.inserted_firms}
    checkpoint=imp.processed_records or 0
    processed=checkpoint; inserted=imp.inserted_firms or 0; imp.status="processing"; db.commit()
    try:
        batch=[]; last_row=checkpoint
        for rowno,record in enumerate(iter_dataset(imp.file_path,imp.file_format),start=1):
            if rowno<=checkpoint: continue
            batch.append((rowno,record)); last_row=rowno
            if len(batch)>=settings.import_batch_size:
                persist = _persist_nys_batch if imp.source_name == NYS_SOURCE_NAME else _persist_batch
                a,b=persist(db,imp,batch); inserted+=b
                processed=last_row; imp.processed_records=processed; imp.inserted_firms=inserted; db.commit(); batch=[]
        if batch:
            persist = _persist_nys_batch if imp.source_name == NYS_SOURCE_NAME else _persist_batch
            _,b=persist(db,imp,batch); inserted+=b
            processed=last_row; imp.processed_records=processed; imp.inserted_firms=inserted
        imp.total_records=processed; imp.status="completed"; imp.completed_at=utcnow()
        if imp.source_name == NYS_SOURCE_NAME:
            enqueue(db,f"nys-osm-enrich:{imp.id}","nys_osm_enrich",source_import_id=imp.id,priority=10)
        db.commit()
        return {"processed":processed,"inserted_firms":inserted}
    except Exception as exc:
        db.rollback(); current=db.get(SourceImport,import_id)
        if current: current.status="failed"; current.error_message=str(exc)[:2000]; db.commit()
        raise
def _persist_nys_batch(db, imp, batch):
    """Bulk-import NYS attorney rows as office-level firms plus attorney provenance."""
    prepared = []
    firm_values_by_key = {}

    for rowno, raw in batch:
        row = canonicalize_nys_record(raw)
        if not is_nys_office_record(row):
            continue
        identity_key = build_nys_firm_identity_key(row)
        name = str(row.get("firm_name") or "").strip()
        if not identity_key or not name:
            continue

        address = str(row.get("street_address") or "").strip() or None
        phone = str(row.get("phone_number") or "").strip() or None
        value = {
            "name": name,
            "normalized_name": normalize_name(name),
            "identity_key": identity_key,
            "city": str(row.get("city") or "").strip() or None,
            "state": normalize_state(row.get("state")),
            "address": address,
            "normalized_address": normalize_address(address),
            "zip_code": normalize_zip(row.get("zip_code")),
            "phone": phone,
            "normalized_phone": normalize_phone(phone),
            "website_url": None,
        }
        if identity_key not in firm_values_by_key:
            firm_values_by_key[identity_key] = value
        else:
            existing = firm_values_by_key[identity_key]
            for field in ("city", "state", "address", "normalized_address", "zip_code", "phone", "normalized_phone"):
                if not existing.get(field) and value.get(field):
                    existing[field] = value[field]
        prepared.append((rowno, row, identity_key))

    if not prepared:
        return 0, 0

    keys = list(firm_values_by_key)
    existing_keys = set(
        db.scalars(select(Firm.identity_key).where(Firm.identity_key.in_(keys))).all()
    )
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        insert_firms = pg_insert(Firm).values(list(firm_values_by_key.values()))
    elif dialect == "sqlite":
        insert_firms = sqlite_insert(Firm).values(list(firm_values_by_key.values()))
    else:
        raise RuntimeError(f"Unsupported database dialect for NYS bulk import: {dialect}")

    statement = insert_firms.on_conflict_do_update(
        index_elements=[Firm.identity_key],
        set_={
            "city": func.coalesce(Firm.city, insert_firms.excluded.city),
            "state": func.coalesce(Firm.state, insert_firms.excluded.state),
            "address": func.coalesce(Firm.address, insert_firms.excluded.address),
            "normalized_address": func.coalesce(Firm.normalized_address, insert_firms.excluded.normalized_address),
            "zip_code": func.coalesce(Firm.zip_code, insert_firms.excluded.zip_code),
            "phone": func.coalesce(Firm.phone, insert_firms.excluded.phone),
            "normalized_phone": func.coalesce(Firm.normalized_phone, insert_firms.excluded.normalized_phone),
            "updated_at": utcnow(),
        },
    ).returning(Firm.id, Firm.identity_key)

    firm_id_by_key = {identity: firm_id for firm_id, identity in db.execute(statement).all()}
    source_records = []
    attorney_candidates = []
    for rowno, row, identity_key in prepared:
        firm_id = firm_id_by_key[identity_key]
        source_records.append(
            {
                "firm_id": firm_id,
                "source_import_id": imp.id,
                "row_number": rowno,
                "source_name": imp.source_name,
                "source_url": row.get("source_url"),
                "raw_record": _safe(row),
            }
        )
        attorney_name = str(row.get("attorney_name") or "").strip()
        bar_number = str(row.get("bar_number") or "").strip()
        if attorney_name and bar_number:
            attorney_candidates.append(
                {
                    "row_number": rowno,
                    "firm_id": firm_id,
                    "name": attorney_name,
                    "bar_number": bar_number,
                    "state": "NY",
                }
            )

    # Source records are retained for row-level provenance. Bulk execution avoids
    # issuing several SELECT/INSERT round trips for each of the 400k+ attorneys.
    source_record_id_by_row: dict[int, int] = {}
    if source_records:
        db.execute(insert(SourceRecord), source_records)
        row_numbers = [item["row_number"] for item in source_records]
        source_record_id_by_row = {
            row_number: source_record_id
            for source_record_id, row_number in db.execute(
                select(SourceRecord.id, SourceRecord.row_number).where(
                    SourceRecord.source_import_id == imp.id,
                    SourceRecord.row_number.in_(row_numbers),
                )
            ).all()
        }

    new_attorneys = []
    if attorney_candidates:
        firm_ids = list({item["firm_id"] for item in attorney_candidates})
        bar_numbers = list({item["bar_number"] for item in attorney_candidates})
        existing_attorneys = set(
            db.execute(
                select(Attorney.firm_id, Attorney.bar_number).where(
                    Attorney.firm_id.in_(firm_ids),
                    Attorney.bar_number.in_(bar_numbers),
                )
            ).all()
        )
        seen = set(existing_attorneys)
        for item in attorney_candidates:
            row_number = item.pop("row_number")
            key = (item["firm_id"], item["bar_number"])
            if key not in seen:
                source_record_id = source_record_id_by_row.get(row_number)
                if source_record_id is None:
                    raise RuntimeError(
                        f"Missing NYS source-record provenance for CSV row {row_number}."
                    )
                item["source_record_id"] = source_record_id
                new_attorneys.append(item)
                seen.add(key)
        if new_attorneys:
            db.execute(insert(Attorney), new_attorneys)

    inserted_firms = len(set(keys) - existing_keys)
    return len(prepared), inserted_firms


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
