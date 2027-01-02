import ipaddress, logging, re, socket, time, urllib.robotparser, xml.etree.ElementTree as ET
from io import BytesIO
from types import SimpleNamespace

from urllib.parse import urljoin, urlparse, urldefrag
import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from app.config import settings
from app.models import CrawlUrl, CrawledPage, Domain, Email, EmailObservation, SuppressionEntry, utcnow
from app.extraction import extract_emails
from app.validation import validate_business_email
from app.normalize import registrable_domain
from pypdf import PdfReader

log=logging.getLogger(__name__)
class CrawlError(RuntimeError):
    def __init__(self,message,retryable=True,retry_after_seconds=None,category="crawl_error"):
        super().__init__(message); self.retryable=retryable; self.retry_after_seconds=retry_after_seconds; self.category=category

def _same_site(url,domain):
    host=(urlparse(url).hostname or "").lower().rstrip(".")
    return host==domain or host.endswith("."+domain)

def _assert_safe_request_target(request: httpx.Request, base_domain: str) -> None:
    """Reject redirects or DNS targets that could reach non-public/internal networks."""
    url = request.url
    host = (url.host or "").lower().rstrip(".")
    if url.scheme not in {"http", "https"} or not host:
        raise CrawlError("Blocked non-HTTP or hostless crawl target", False, category="unsafe_target")
    if url.username or url.password:
        raise CrawlError("Blocked URL containing credentials", False, category="unsafe_target")
    if url.port not in {None, 80, 443}:
        raise CrawlError("Blocked non-standard crawl port", False, category="unsafe_target")
    if not (host == base_domain or host.endswith("." + base_domain)):
        raise CrawlError("Blocked redirect outside the verified firm domain", False, category="cross_domain_redirect")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise CrawlError("Blocked IP-literal crawl target", False, category="unsafe_target")

    port = url.port or (443 if url.scheme == "https" else 80)
    try:
        resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise CrawlError(f"Could not resolve crawl host: {exc}", True, category="dns_resolution") from exc
    addresses = {ipaddress.ip_address(item[4][0]) for item in resolved}
    if not addresses or any(not address.is_global for address in addresses):
        raise CrawlError("Blocked host resolving to a non-public IP address", False, category="unsafe_target")


def _request_target_guard(base_domain: str):
    def guard(request: httpx.Request) -> None:
        # HTTPX request hooks run for redirected requests too, so every hop is
        # checked before it is sent rather than checking only the final response.
        _assert_safe_request_target(request, base_domain)
    return guard

def _clean_url(url):
    url,_=urldefrag(url)
    p=urlparse(url)
    if p.scheme not in {"http","https"} or not p.hostname: return None
    # Do not queue static assets: they cannot contain crawlable page text and can
    # otherwise consume most of the per-site request budget on media-heavy sites.
    static_asset_suffixes = (
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".avif", ".bmp",
        ".ico", ".tif", ".tiff", ".css", ".js", ".mjs", ".cjs",
        ".woff", ".woff2", ".ttf", ".otf", ".eot",
        ".mp3", ".mp4", ".mpeg", ".mpg", ".webm", ".wav", ".ogg", ".mov", ".avi",
        ".zip", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    )
    if p.path.lower().endswith(static_asset_suffixes): return None
    if any(x in p.path.lower() for x in ("/login","/wp-admin","/calendar","/events/")): return None
    return p._replace(query="",fragment="").geturl()


def _crawl_link_priority(url: str, link_text: str = "") -> int:
    """Rank public firm pages so contact details are tried before attorney bios."""
    segments = [part.casefold() for part in urlparse(url).path.split("/") if part]
    visible = (link_text or "").casefold()
    path = "/".join(segments)
    signal = f"{visible} {path}"

    if any(term in signal for term in ("contact", "get-in-touch", "email")):
        return 250
    if any(term in signal for term in ("about", "our-firm", "the-firm")):
        return 220
    if any(term in signal for term in ("office", "location")):
        return 205
    if "firm" in visible:
        return 190

    directory_segments = {
        "attorney", "attorneys", "our-attorneys", "lawyer", "lawyers",
        "team", "our-team", "people", "staff", "professionals",
    }
    directory_indexes = [
        index for index, segment in enumerate(segments)
        if segment in directory_segments
    ]
    if directory_indexes:
        # Individual bios such as /attorneys/jane-doe remain eligible, but
        # cannot outrank the firm's actual contact/about pages.
        if any(index < len(segments) - 1 for index in directory_indexes):
            return 95
        return 175
    if any(term in visible for term in ("attorney", "lawyer", "team", "staff", "people")):
        return 160
    return 0


def _get_limited(client,url,limit):
    # Stream response bodies so an unexpectedly large page cannot exhaust worker memory.
    with client.stream("GET",url) as response:
        ctype=response.headers.get("content-type","").split(";")[0].lower()
        is_pdf = ctype == "application/pdf" or urlparse(str(response.url)).path.lower().endswith(".pdf")
        if response.status_code>=400 or (ctype not in {"text/html","application/xhtml+xml"} and not is_pdf):
            return SimpleNamespace(status_code=response.status_code,url=response.url,headers=response.headers,
                                   content=b"",text="",encoding="utf-8")
        body=bytearray()
        for chunk in response.iter_bytes():
            body.extend(chunk)
            if len(body)>limit:
                raise CrawlError(f"Response exceeded configured {limit}-byte limit",False,category="response_too_large")
        content=bytes(body)
        encoding=response.encoding or "utf-8"
        return SimpleNamespace(status_code=response.status_code,url=response.url,headers=response.headers,
                               content=content,text=content.decode(encoding,errors="replace"),encoding=encoding)

SITEMAP_CONTACT_SEGMENTS = {
    "contact", "contact-us", "contactus", "about", "about-us", "about-the-firm",
    "team", "our-team", "attorney", "attorneys", "our-attorneys", "people",
    "staff", "office", "offices", "location", "locations", "firm", "our-firm",
}


def _is_high_signal_sitemap_url(url: str) -> bool:
    """Keep sitemap fallback focused on likely contact and firm-profile pages."""
    segments = {part.casefold() for part in urlparse(url).path.split("/") if part}
    return any(
        segment in SITEMAP_CONTACT_SEGMENTS
        or segment.startswith(("contact-", "our-attorney-"))
        for segment in segments
    )


def _sitemap_urls(client,root,base,robots):
    # Sitemaps are a fallback, not a prerequisite for checking the homepage and
    # common contact pages. Keep this optional discovery bounded in time and size.
    pending=[urljoin(root,"/sitemap.xml")]
    found=[]
    seen=set()
    documents_read=0
    contact_url_limit = max(
        0,
        min(settings.crawl_sitemap_max_urls, settings.crawl_sitemap_max_contact_urls),
    )
    while (
        pending
        and len(found) < contact_url_limit
        and documents_read < settings.crawl_sitemap_max_documents
    ):
        sitemap=pending.pop(0)
        if documents_read:
            time.sleep(settings.crawl_request_delay_seconds)
        if sitemap in seen or not _same_site(sitemap,base) or not robots.can_fetch(settings.crawl_user_agent,sitemap):
            continue
        seen.add(sitemap)
        documents_read += 1
        try:
            with client.stream(
                "GET",
                sitemap,
                timeout=settings.crawl_sitemap_timeout_seconds,
            ) as response:
                if response.status_code==429:
                    retry=response.headers.get("Retry-After")
                    try: retry=float(retry)
                    except (TypeError,ValueError): retry=60
                    raise CrawlError("Sitemap returned HTTP 429",True,retry,"http_429")
                if response.status_code!=200:
                    continue
                body=bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body)>min(settings.crawl_max_response_bytes,1_000_000):
                        body.clear(); break
                if not body: continue
            xml=ET.fromstring(bytes(body))
        except CrawlError:
            raise
        except (httpx.HTTPError,ET.ParseError,ValueError):
            continue
        for node in xml.iter():
            if node.tag.rsplit("}",1)[-1]!="loc" or not node.text: continue
            candidate=_clean_url(urljoin(sitemap,node.text.strip()))
            if not candidate or not _same_site(candidate,base): continue
            if xml.tag.rsplit("}",1)[-1]=="sitemapindex":
                if candidate not in seen and len(pending)<10: pending.append(candidate)
            elif _is_high_signal_sitemap_url(candidate) and robots.can_fetch(settings.crawl_user_agent,candidate):
                found.append(candidate)
                if len(found) >= contact_url_limit: break
    return list(dict.fromkeys(found))


def _common_contact_urls(root, base, robots):
    """Return a small set of conventional same-domain contact/team paths."""
    paths = (
        "/contact",
        "/contact-us",
        "/attorneys",
        "/about-us",
    )
    urls = []
    for path in paths:
        candidate = _clean_url(urljoin(root, path))
        if candidate and _same_site(candidate, base) and robots.can_fetch(settings.crawl_user_agent, candidate):
            urls.append(candidate)
    return list(dict.fromkeys(urls))


def _robots(client,root):
    url=urljoin(root,"/robots.txt")
    try:
        r=client.get(url)
        if r.status_code>=500: raise CrawlError(f"robots.txt HTTP {r.status_code}",True,category="robots_server_error")
        if r.status_code in (401,403): raise CrawlError(f"robots.txt access restricted: HTTP {r.status_code}",False,category="robots_blocked")
        if r.status_code==429:
            retry=r.headers.get("Retry-After")
            try: retry=float(retry)
            except (TypeError,ValueError): retry=60
            raise CrawlError("robots.txt returned HTTP 429",True,retry,"http_429")
        if r.status_code >= 400:
            # RFC 9309 treats an unavailable robots.txt (4xx other than explicit
            # access denial/rate limiting handled above) as no published rules.
            # An unparsed RobotFileParser returns False for every URL, silently
            # preventing crawls of sites that simply do not publish robots.txt.
            parser = urllib.robotparser.RobotFileParser()
            parser.set_url(url)
            parser.parse([])
            return parser
        parser=urllib.robotparser.RobotFileParser(); parser.set_url(url); parser.parse(r.text.splitlines()); return parser
    except httpx.HTTPError as exc:
        raise CrawlError(f"Could not retrieve robots.txt: {exc}",True,category="robots_unavailable") from exc


def _extract_pdf_text(content: bytes) -> str:
    """Extract bounded text from a public PDF; never parse unbounded files."""
    reader = PdfReader(BytesIO(content), strict=False)
    page_limit = max(1, settings.crawl_pdf_max_pages)
    pieces = []
    for page in reader.pages[:page_limit]:
        text = page.extract_text() or ""
        if text:
            pieces.append(text[:100_000])
    return "\n".join(pieces)[:1_000_000]


def inspect_candidate_website(url: str, max_pages: int = 3) -> dict:
    """Fetch a few public homepage/contact pages to verify a saved website candidate.

    This pre-verification probe obeys robots.txt, same-domain redirects, public-IP
    checks, request delays, timeouts and response-size limits. It never persists
    contacts or creates a Domain; the candidate must pass firm identity checks first.
    """
    base = registrable_domain(url)
    headers = {"User-Agent": settings.crawl_user_agent, "Accept": "text/html,application/xhtml+xml"}
    timeout = httpx.Timeout(settings.crawl_timeout_seconds)
    result = {
        "title": "",
        "headings": [],
        "description": "",
        "text": "",
        "pages": 0,
        "blocked": False,
        "last_http_status": None,
        "last_content_type": None,
        "last_final_url": None,
    }
    try:
        with httpx.Client(
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
            max_redirects=settings.crawl_max_redirects,
            trust_env=False,
            event_hooks={"request": [_request_target_guard(base)]},
        ) as client:
            robots = _robots(client, url)
            start = _clean_url(url)
            if not start or not robots.can_fetch(settings.crawl_user_agent, start):
                result["blocked"] = True
                return result
            queue = [start]
            queued = {start}
            visited = set()
            text_parts = []
            headings = []
            while queue and len(visited) < max(1, min(max_pages, 3)):
                target = queue.pop(0)
                if target in visited or not _same_site(target, base):
                    continue
                if not robots.can_fetch(settings.crawl_user_agent, target):
                    continue
                if visited:
                    time.sleep(settings.crawl_request_delay_seconds)
                response = _get_limited(client, target, settings.crawl_max_response_bytes)
                visited.add(target)
                result["last_http_status"] = response.status_code
                result["last_final_url"] = str(response.url)
                result["last_content_type"] = (
                    response.headers.get("content-type", "").split(";")[0].lower()
                )
                if response.status_code == 429:
                    retry = response.headers.get("Retry-After")
                    try:
                        retry = float(retry)
                    except (TypeError, ValueError):
                        retry = 60
                    raise CrawlError("Candidate website returned HTTP 429", True, retry, "http_429")
                if response.status_code >= 500:
                    raise CrawlError(
                        f"Candidate website server error HTTP {response.status_code}",
                        True,
                        category="http_5xx",
                    )
                if response.status_code in (401, 403):
                    result["blocked"] = True
                    continue
                if response.status_code >= 400:
                    continue
                ctype = result["last_content_type"] or ""
                if ctype not in {"text/html", "application/xhtml+xml"}:
                    continue
                final_url = str(response.url)
                if not _same_site(final_url, base):
                    continue
                soup = BeautifulSoup(response.text, "html.parser")
                if not result["title"] and soup.title:
                    result["title"] = soup.title.get_text(" ", strip=True)[:300]
                if not result["description"]:
                    meta = soup.find("meta", attrs={"name": re.compile("^description$", re.I)})
                    if meta:
                        result["description"] = str(meta.get("content") or "")[:500]
                for heading in soup.select("h1, h2")[:12]:
                    value = heading.get_text(" ", strip=True)
                    if value and value not in headings:
                        headings.append(value[:240])
                body = soup.get_text(" ", strip=True)
                if body:
                    text_parts.append(body[:18_000])
                result["pages"] = len(visited)
                candidate_links: dict[str, int] = {}
                for anchor in soup.select("a[href]"):
                    href = _clean_url(urljoin(final_url, anchor.get("href", "")))
                    if not href or href in queued or not _same_site(href, base):
                        continue
                    priority = _crawl_link_priority(href, anchor.get_text(" ", strip=True))
                    if priority:
                        candidate_links[href] = max(candidate_links.get(href, 0), priority)
                for href, _priority in sorted(
                    candidate_links.items(), key=lambda item: (-item[1], item[0])
                )[:8]:
                    queue.append(href)
                    queued.add(href)
            result["headings"] = headings[:20]
            result["text"] = " ".join(text_parts)[:50_000]
            if result["pages"] == 0 and not result.get("error"):
                result["failure_reason"] = (
                    "robots_or_access_restricted" if result["blocked"] else "no_usable_html_pages"
                )
            return result
    except (httpx.HTTPError, CrawlError, OSError, ValueError) as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:500]
        result["error_category"] = getattr(exc, "category", type(exc).__name__.lower())
        result["retryable"] = bool(getattr(exc, "retryable", isinstance(exc, (httpx.HTTPError, OSError))))
        return result


def _refresh_email_validation_if_needed(email) -> bool:
    """Recheck non-positive DNS/MX results when a later crawl sees the address again."""
    if email.syntax_status != "valid" or email.mx_status == "mx_found":
        return False

    status = validate_business_email(email.normalized_email)
    # A transient timeout must not overwrite a previously recorded DNS result.
    if status.dns_status == "unknown" or status.mx_status == "unknown":
        return False

    email.syntax_status = status.syntax_status
    email.dns_status = status.dns_status
    email.mx_status = status.mx_status
    return True


def _email_candidate_priority(item):
    """Keep contact mailboxes ahead of departmental and individual addresses."""
    categories = {
        "general_business": 0,
        "client_intake": 1,
        "unclassified": 2,
        "departmental": 3,
        "named_professional": 4,
    }
    methods = {"mailto": 0, "cloudflare_obfuscation": 1, "json_ld": 2}
    return (
        categories.get(item.email_category, 5),
        -item.confidence_score,
        methods.get(item.extraction_method, 3),
        item.normalized_email,
    )


def _has_verified_contact(db, registrable_domain: str) -> bool:
    return db.scalar(
        select(EmailObservation.id)
        .join(Email, Email.id == EmailObservation.email_id)
        .join(Domain, Domain.id == EmailObservation.domain_id)
        .where(
            Domain.registrable_domain == registrable_domain,
            Email.syntax_status == "valid",
            Email.dns_status == "resolved",
            Email.mx_status == "mx_found",
            ~Email.normalized_email.in_(select(SuppressionEntry.normalized_email)),
        )
        .limit(1)
    ) is not None


def crawl_verified_domain(db,domain):
    started_at = time.monotonic()
    if domain.verification_status!="verified": raise CrawlError("Refusing to crawl an unverified domain",False,"", "unverified_domain")
    # A verified public result already exists for this website. The site-level
    # contract is one contact per website, so a refresh must not recrawl it.
    if _has_verified_contact(db, domain.registrable_domain):
        # Previous continuation-loop releases may have left URL rows queued.
        # This site already satisfies the one-contact contract, so close those
        # stale rows before returning; otherwise the worker can keep scheduling
        # zero-page continuation jobs from the leftover queue.
        pending_rows = db.scalars(
            select(CrawlUrl).where(
                CrawlUrl.domain_id == domain.id,
                CrawlUrl.status == "queued",
            )
        ).all()
        for pending_row in pending_rows:
            pending_row.status = "skipped"
            pending_row.last_error = (
                "An unsuppressed syntax/DNS/MX-qualified contact already exists for this website"
            )
        domain.last_crawled_at = utcnow()
        db.commit()
        return {
            "pages": 0,
            "page_requests": 0,
            "emails": 1,
            "queued_urls_closed": len(pending_rows),
            "duration_seconds": round(time.monotonic()-started_at, 3),
            "robots_seconds": 0.0,
            "sitemap_seconds": 0.0,
            "page_fetch_seconds": 0.0,
            "email_validation_seconds": 0.0,
            "stopped_after_verified_email": True,
            "already_had_verified_email": True,
        }
    root=domain.website_url
    base=domain.registrable_domain
    max_page_requests = max(1, settings.crawl_max_page_requests_per_site)
    prior_site_page_requests = int(
        db.scalar(
            select(func.count(func.distinct(CrawlUrl.url)))
            .select_from(CrawlUrl)
            .join(Domain, Domain.id == CrawlUrl.domain_id)
            .where(
                Domain.registrable_domain == domain.registrable_domain,
                CrawlUrl.last_http_status.is_not(None),
            )
        )
        or 0
    )
    if prior_site_page_requests >= max_page_requests:
        pending_rows = db.scalars(
            select(CrawlUrl).where(
                CrawlUrl.domain_id == domain.id,
                CrawlUrl.status == "queued",
            )
        ).all()
        for pending_row in pending_rows:
            pending_row.status = "skipped"
            pending_row.last_error = "Per-website page-request budget exhausted"
        domain.last_crawled_at = utcnow()
        db.commit()
        return {
            "pages": 0,
            "page_requests": 0,
            "emails": 0,
            "duration_seconds": round(time.monotonic() - started_at, 3),
            "page_request_budget_reached": True,
            "site_page_requests_before": prior_site_page_requests,
            "site_page_request_budget": max_page_requests,
        }
    headers={"User-Agent":settings.crawl_user_agent,"Accept":"text/html,application/xhtml+xml"}
    timeout=httpx.Timeout(settings.crawl_timeout_seconds)
    robots_seconds = sitemap_seconds = fetch_seconds = validation_seconds = 0.0
    with httpx.Client(headers=headers,timeout=timeout,follow_redirects=True,max_redirects=settings.crawl_max_redirects,trust_env=False,event_hooks={"request":[_request_target_guard(base)]}) as client:
        robots_started = time.monotonic()
        robots=_robots(client,root)
        robots_seconds = time.monotonic() - robots_started
        start=_clean_url(root)
        if not start or not robots.can_fetch(settings.crawl_user_agent, start):
            reason = "invalid_start_url" if not start else "site_root_disallowed_by_robots"
            queued_rows = db.scalars(
                select(CrawlUrl).where(
                    CrawlUrl.domain_id == domain.id,
                    CrawlUrl.status == "queued",
                )
            ).all()
            for queued_row in queued_rows:
                queued_row.status = "blocked"
                queued_row.last_error = reason
            domain.last_crawled_at = utcnow()
            db.commit()
            return {
                "pages": 0,
                "emails": 0,
                "blocked": True,
                "blocked_urls": len(queued_rows),
            }
        start_row = db.scalar(
            select(CrawlUrl).where(CrawlUrl.domain_id == domain.id, CrawlUrl.url == start)
        )
        if start_row is None:
            db.add(CrawlUrl(domain_id=domain.id, url=start, depth=0, priority=260, status="queued"))
            db.commit()
        # Check high-signal contact paths first. Sitemaps can be slow or contain
        # hundreds of URLs, so they are added only after the quick first-page pass
        # has not produced a fully validated address.
        seed_urls = [(url, _crawl_link_priority(url) or 150) for url in _common_contact_urls(root, base, robots)]
        for seed_url, priority in seed_urls:
            stmt=(pg_insert(CrawlUrl) if db.get_bind().dialect.name=="postgresql" else sqlite_insert(CrawlUrl)).values(
                domain_id=domain.id,url=seed_url,depth=1,priority=priority,status="queued")
            db.execute(stmt.on_conflict_do_nothing(index_elements=["domain_id","url"]))
        # Re-rank existing queued rows too. Older versions gave all matching
        # internal links the same priority, which can leave attorney bios ahead
        # of contact pages in an already-populated database.
        queued_rows = db.scalars(
            select(CrawlUrl).where(
                CrawlUrl.domain_id == domain.id,
                CrawlUrl.status == "queued",
            )
        ).all()
        for queued_row in queued_rows:
            queued_row.priority = 260 if queued_row.url == start else (_crawl_link_priority(queued_row.url) or 50)
        db.commit()
        pages=0
        page_requests=0
        visited=set()
        sitemap_seeded=False
        found_verified_email=False
        while (
            pages < settings.crawl_max_pages
            and prior_site_page_requests + page_requests < max_page_requests
        ):
            row=db.scalar(select(CrawlUrl).where(CrawlUrl.domain_id==domain.id,CrawlUrl.status=="queued").order_by(CrawlUrl.priority.desc(),CrawlUrl.depth.asc(),CrawlUrl.id.asc()).limit(1))
            if not row:
                if not sitemap_seeded and not found_verified_email and page_requests > 0:
                    sitemap_seeded=True
                    time.sleep(settings.crawl_request_delay_seconds)
                    sitemap_started=time.monotonic()
                    sitemap_urls=_sitemap_urls(client,root,base,robots)
                    sitemap_seconds += time.monotonic()-sitemap_started
                    for sitemap_url in sitemap_urls:
                        stmt=(pg_insert(CrawlUrl) if db.get_bind().dialect.name=="postgresql" else sqlite_insert(CrawlUrl)).values(
                            domain_id=domain.id,url=sitemap_url,depth=1,priority=_crawl_link_priority(sitemap_url) or 50,status="queued")
                        db.execute(stmt.on_conflict_do_nothing(index_elements=["domain_id","url"]))
                    db.commit()
                    row=db.scalar(select(CrawlUrl).where(CrawlUrl.domain_id==domain.id,CrawlUrl.status=="queued").order_by(CrawlUrl.priority.desc(),CrawlUrl.depth.asc(),CrawlUrl.id.asc()).limit(1))
                if not row:
                    break
            url=row.url
            # Older queue rows may still contain media URLs from before the
            # static-asset filter was introduced. Close them without an HTTP request.
            if not _clean_url(url):
                row.status="skipped"
                row.last_error="Non-page static asset URL excluded from crawling"
                db.commit()
                continue
            if url in visited:
                row.status="skipped"; db.commit(); continue
            visited.add(url)
            if not _same_site(url,base) or not robots.can_fetch(settings.crawl_user_agent,url):
                row.status="blocked"; db.commit(); continue
            # Keep the configured politeness delay between robots/sitemap
            # requests and page requests, including the first page fetch.
            time.sleep(settings.crawl_request_delay_seconds)
            page_requests += 1
            fetch_started=time.monotonic()
            try:
                response=_get_limited(client,url,settings.crawl_max_response_bytes)
                fetch_seconds += time.monotonic()-fetch_started
            except httpx.TooManyRedirects as exc:
                fetch_seconds += time.monotonic()-fetch_started
                row.status="failed"; row.last_error="Too many redirects"; db.commit(); continue
            except httpx.HTTPError as exc:
                fetch_seconds += time.monotonic()-fetch_started
                # Isolate a broken page so it cannot repeatedly block the
                # firm's other queued contact pages.
                row.status = "failed"
                row.last_error = f"{type(exc).__name__}: {exc}"[:1000]
                db.commit()
                continue
            except CrawlError as exc:
                fetch_seconds += time.monotonic()-fetch_started
                row.last_error = str(exc)[:1000]
                # Rate limiting remains a site-level retry. Other request
                # failures are isolated to this URL so remaining pages run.
                row.status = "queued" if exc.category == "http_429" else (
                    "failed" if exc.retryable else "skipped"
                )
                db.commit()
                if exc.category == "http_429":
                    raise
                continue
            if response.status_code==429:
                retry=response.headers.get("Retry-After")
                try: retry=float(retry)
                except (TypeError,ValueError): retry=60
                row.status="queued"; row.last_http_status=429; db.commit()
                raise CrawlError("HTTP 429 rate limited",True,retry,"http_429")
            if response.status_code in (401,403):
                row.status="blocked"; row.last_http_status=response.status_code
                row.last_error=f"Access blocked: HTTP {response.status_code}"
                db.commit()
                continue
            if response.status_code>=500:
                row.status="failed"
                row.last_http_status=response.status_code
                row.last_error=f"Server error HTTP {response.status_code}"
                db.commit()
                continue
            row.last_http_status=response.status_code
            final_url=str(response.url)
            ctype=response.headers.get("content-type","").split(";")[0].lower()
            is_pdf = ctype == "application/pdf" or urlparse(final_url).path.lower().endswith(".pdf")
            if response.status_code>=400 or (ctype not in {"text/html","application/xhtml+xml"} and not is_pdf) or len(response.content)>settings.crawl_max_response_bytes:
                row.status="skipped"; row.last_error="Unsupported content type, HTTP error, or response too large"; db.commit(); continue
            if not _same_site(final_url,base):
                row.status="blocked"; row.last_error="Cross-domain redirect"; db.commit(); continue
            if is_pdf:
                try:
                    page_document = _extract_pdf_text(response.content)
                except Exception as exc:
                    row.status="skipped"; row.last_error=f"PDF text extraction failed: {type(exc).__name__}"; db.commit(); continue
                page_soup = None
            else:
                page_document = response.text
                page_soup = BeautifulSoup(response.text, "lxml")
            page=db.scalar(select(CrawledPage).where(CrawledPage.domain_id==domain.id,CrawledPage.url==final_url))
            if not page:
                page=CrawledPage(domain_id=domain.id,url=final_url,http_status=response.status_code,content_type=ctype)
                db.add(page); db.flush()
            else:
                page.http_status=response.status_code; page.content_type=ctype; page.crawl_timestamp=utcnow()
            candidates=sorted(
                extract_emails(page_document, final_url, page_soup),
                key=_email_candidate_priority,
            )
            for item in candidates:
                # Never create a result from an address that has not passed
                # syntax validation and a positive, explicit MX lookup.
                if db.scalar(
                    select(SuppressionEntry.id).where(
                        SuppressionEntry.normalized_email == item.normalized_email
                    )
                ) is not None:
                    continue
                email=db.scalar(select(Email).where(Email.normalized_email==item.normalized_email))
                if email is None:
                    validation_started=time.monotonic()
                    status=validate_business_email(item.normalized_email)
                    validation_seconds += time.monotonic()-validation_started
                    if (
                        status.syntax_status != "valid"
                        or status.dns_status != "resolved"
                        or status.mx_status != "mx_found"
                    ):
                        continue
                    email=Email(normalized_email=item.normalized_email,syntax_status=status.syntax_status,
                                dns_status=status.dns_status,mx_status=status.mx_status); db.add(email); db.flush()
                else:
                    validation_started=time.monotonic()
                    _refresh_email_validation_if_needed(email)
                    validation_seconds += time.monotonic()-validation_started
                    if (
                        email.syntax_status != "valid"
                        or email.dns_status != "resolved"
                        or email.mx_status != "mx_found"
                    ):
                        continue
                obs=db.scalar(select(EmailObservation).where(EmailObservation.email_id==email.id,EmailObservation.page_id==page.id))
                if obs:
                    obs.last_seen=utcnow()
                else:
                    db.add(EmailObservation(email_id=email.id,firm_id=domain.firm_id,domain_id=domain.id,page_id=page.id,
                        source_url=final_url,original_representation=item.original_representation[:500],
                        extraction_method=item.extraction_method,context_snippet=item.context_snippet[:1000],
                        confidence_score=item.confidence_score,email_category=item.email_category))
                found_verified_email=True
                break
            row.status="completed"; row.last_error=None
            pages+=1
            if found_verified_email:
                # One qualifying address is the requested output for this site.
                # Do not keep crawling alternative pages or schedule continuations.
                pending_rows=db.scalars(select(CrawlUrl).where(
                    CrawlUrl.domain_id==domain.id,
                    CrawlUrl.status=="queued",
                )).all()
                for pending_row in pending_rows:
                    pending_row.status="skipped"
                    pending_row.last_error="One MX-verified contact was found for this website"
                db.commit()
                break
            if (
                not sitemap_seeded
                and page_requests >= settings.crawl_fast_page_limit
                and pages < settings.crawl_max_pages
            ):
                sitemap_seeded=True
                time.sleep(settings.crawl_request_delay_seconds)
                sitemap_started=time.monotonic()
                sitemap_urls=_sitemap_urls(client,root,base,robots)
                sitemap_seconds += time.monotonic()-sitemap_started
                for sitemap_url in sitemap_urls:
                    stmt=(pg_insert(CrawlUrl) if db.get_bind().dialect.name=="postgresql" else sqlite_insert(CrawlUrl)).values(
                        domain_id=domain.id,url=sitemap_url,depth=1,priority=_crawl_link_priority(sitemap_url) or 50,status="queued")
                    db.execute(stmt.on_conflict_do_nothing(index_elements=["domain_id","url"]))
            next_urls: dict[str, int] = {}
            if page_soup is not None and row.depth < settings.crawl_max_depth:
                for anchor in page_soup.select("a[href]"):
                    target = _clean_url(urljoin(final_url, anchor.get("href", "")))
                    if not target or not _same_site(target, base):
                        continue
                    priority = _crawl_link_priority(target, anchor.get_text(" ", strip=True))
                    if priority:
                        next_urls[target] = max(next_urls.get(target, 0), priority)
            prioritized_urls = sorted(
                next_urls.items(), key=lambda item: (-item[1], item[0])
            )[:30]
            for target,priority in prioritized_urls:
                stmt=(pg_insert(CrawlUrl) if db.get_bind().dialect.name=="postgresql" else sqlite_insert(CrawlUrl)).values(
                    domain_id=domain.id,url=target,depth=row.depth+1,priority=priority,status="queued")
                db.execute(stmt.on_conflict_do_nothing(index_elements=["domain_id","url"]))
            db.commit()
        page_request_budget_reached = (
            not found_verified_email
            and prior_site_page_requests + page_requests >= max_page_requests
        )
        if page_request_budget_reached:
            pending_rows = db.scalars(
                select(CrawlUrl).where(
                    CrawlUrl.domain_id == domain.id,
                    CrawlUrl.status == "queued",
                )
            ).all()
            for pending_row in pending_rows:
                pending_row.status = "skipped"
                pending_row.last_error = "Per-website page-request budget exhausted"
        domain.last_crawled_at=utcnow(); db.commit()
        has_verified_contact = _has_verified_contact(db, domain.registrable_domain)
        return {
            "pages": pages,
            "page_requests": page_requests,
            "site_page_requests_before": prior_site_page_requests,
            "site_page_requests_total": prior_site_page_requests + page_requests,
            "site_page_request_budget": max_page_requests,
            "page_request_budget_reached": page_request_budget_reached,
            "emails": int(has_verified_contact),
            "duration_seconds": round(time.monotonic()-started_at, 3),
            "robots_seconds": round(robots_seconds, 3),
            "sitemap_seconds": round(sitemap_seconds, 3),
            "page_fetch_seconds": round(fetch_seconds, 3),
            "email_validation_seconds": round(validation_seconds, 3),
            "stopped_after_verified_email": found_verified_email,
        }
