"""Optional URL-index enrichment for domains already verified by the operator."""
import json, logging, urllib.robotparser
from urllib.parse import urlparse
import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from app.config import settings
from app.models import CrawlUrl
log=logging.getLogger(__name__)

def seed_common_crawl_urls(db,domain):
    endpoint=settings.common_crawl_index_url
    if not endpoint or domain.verification_status!="verified": return 0
    root=domain.website_url
    robots_url=f"{urlparse(root).scheme}://{urlparse(root).netloc}/robots.txt"
    parser=urllib.robotparser.RobotFileParser()
    try:
        with httpx.Client(timeout=15,headers={"User-Agent":settings.crawl_user_agent},follow_redirects=True,max_redirects=3) as client:
            r=client.get(robots_url)
            if r.status_code in (401,403,429) or r.status_code>=500: return 0
            parser.set_url(robots_url); parser.parse(r.text.splitlines() if r.status_code<400 else [])
            result=client.get(endpoint,params={"url":f"*.{domain.registrable_domain}/*","output":"json","pageSize":settings.common_crawl_max_urls})
            result.raise_for_status()
        count=0
        for line in result.text.splitlines():
            if count>=settings.common_crawl_max_urls: break
            try: record=json.loads(line)
            except json.JSONDecodeError: continue
            url=record.get("url")
            if not url: continue
            parsed=urlparse(url)
            host=(parsed.hostname or "").lower()
            if parsed.scheme not in {"http","https"} or not (host==domain.registrable_domain or host.endswith("."+domain.registrable_domain)): continue
            if not parser.can_fetch(settings.crawl_user_agent,url): continue
            if any(parsed.path.lower().endswith(x) for x in (".pdf",".jpg",".jpeg",".png",".zip",".doc",".docx")): continue
            stmt=(pg_insert(CrawlUrl) if db.get_bind().dialect.name=="postgresql" else sqlite_insert(CrawlUrl)).values(
                domain_id=domain.id,url=url.split("#",1)[0],depth=1,priority=1,status="queued")
            inserted=db.execute(stmt.on_conflict_do_nothing(index_elements=["domain_id","url"]))
            count+=max(0,inserted.rowcount or 0)
        db.commit()
        return count
    except (httpx.HTTPError,ValueError) as exc:
        log.warning("Common Crawl URL-index enrichment failed for %s: %s",domain.registrable_domain,exc)
        return 0
