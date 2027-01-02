from types import SimpleNamespace

from app.extraction import ExtractedEmail
from app.main import _email_observation_statement, stats
from app.models import (
    CrawledPage,
    Domain,
    Email,
    EmailObservation,
    Firm,
    SuppressionEntry,
)


def _site(db, name, domain_name):
    firm = Firm(
        name=name,
        normalized_name=name.casefold(),
        identity_key=f"test:{domain_name}",
        city="New York",
        state="NY",
    )
    db.add(firm)
    db.flush()
    domain = Domain(
        firm_id=firm.id,
        domain=domain_name,
        registrable_domain=domain_name,
        website_url=f"https://{domain_name}",
        discovery_source="test",
        verification_status="verified",
    )
    db.add(domain)
    db.flush()
    page = CrawledPage(
        domain_id=domain.id,
        url=f"https://{domain_name}/contact",
        http_status=200,
        content_type="text/html",
    )
    db.add(page)
    db.flush()
    return firm, domain, page


def _observation(db, firm, domain, page, address, category, confidence=0.95, method="visible_text",
                 syntax="valid", dns="resolved", mx="mx_found"):
    email = Email(
        normalized_email=address,
        syntax_status=syntax,
        dns_status=dns,
        mx_status=mx,
    )
    db.add(email)
    db.flush()
    db.add(
        EmailObservation(
            email_id=email.id,
            firm_id=firm.id,
            domain_id=domain.id,
            page_id=page.id,
            source_url=page.url,
            original_representation=address,
            extraction_method=method,
            confidence_score=confidence,
            email_category=category,
        )
    )
    db.flush()
    return email


def test_api_and_export_select_only_one_verified_email_per_website(db_session):
    firm_a, domain_a, page_a = _site(db_session, "North Law", "northlaw.example")
    _observation(
        db_session, firm_a, domain_a, page_a, "jane.doe@northlaw.example",
        "named_professional", confidence=1.0, method="mailto",
    )
    _observation(
        db_session, firm_a, domain_a, page_a, "billing@northlaw.example",
        "departmental", confidence=1.0, method="mailto",
    )
    _observation(
        db_session, firm_a, domain_a, page_a, "info@northlaw.example",
        "general_business", confidence=0.9,
    )
    _observation(
        db_session, firm_a, domain_a, page_a, "unknown@northlaw.example",
        "general_business", confidence=1.0, method="mailto", dns="unknown", mx="unknown",
    )

    firm_b, domain_b, page_b = _site(db_session, "South Law", "southlaw.example")
    _observation(
        db_session, firm_b, domain_b, page_b, "contact@southlaw.example",
        "general_business",
    )
    db_session.commit()

    rows = db_session.execute(
        _email_observation_statement().order_by(Domain.registrable_domain)
    ).all()

    selected = {domain.registrable_domain: email.normalized_email for email, _obs, _firm, domain in rows}
    assert selected == {
        "northlaw.example": "info@northlaw.example",
        "southlaw.example": "contact@southlaw.example",
    }
    assert stats(db_session)["emails"] == 2


def test_suppressed_first_choice_falls_back_to_next_verified_contact(db_session):
    firm, domain, page = _site(db_session, "Fallback Law", "fallbacklaw.example")
    preferred = _observation(
        db_session, firm, domain, page, "info@fallbacklaw.example", "general_business"
    )
    _observation(
        db_session, firm, domain, page, "intake@fallbacklaw.example", "client_intake"
    )
    db_session.add(SuppressionEntry(normalized_email=preferred.normalized_email))
    db_session.commit()

    rows = db_session.execute(_email_observation_statement()).all()

    assert len(rows) == 1
    assert rows[0][0].normalized_email == "intake@fallbacklaw.example"


def test_crawler_persists_only_mx_verified_addresses_and_reports_one_per_site(db_session, monkeypatch):
    from app import crawler

    firm = Firm(
        name="Crawl Law",
        normalized_name="crawl law",
        identity_key="test:crawl-law",
    )
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id,
        domain="crawllaw.example",
        registrable_domain="crawllaw.example",
        website_url="https://crawllaw.example/",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.commit()

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class AllowRobots:
        def can_fetch(self, _agent, _url):
            return True

    monkeypatch.setattr(crawler.httpx, "Client", FakeClient)
    monkeypatch.setattr(crawler, "_robots", lambda *_args: AllowRobots())
    monkeypatch.setattr(crawler, "_common_contact_urls", lambda *_args: [])
    monkeypatch.setattr(crawler, "_sitemap_urls", lambda *_args: [])
    monkeypatch.setattr(crawler.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        crawler,
        "_get_limited",
        lambda _client, url, _limit: SimpleNamespace(
            status_code=200,
            url=url,
            headers={"content-type": "text/html"},
            content=b"<html><body>Contact</body></html>",
            text="<html><body>Contact</body></html>",
        ),
    )
    monkeypatch.setattr(
        crawler,
        "extract_emails",
        lambda *_args: [
            ExtractedEmail("unresolved@crawllaw.example", "unresolved@crawllaw.example",
                           "visible_text", "contact", 0.95, "general_business"),
            ExtractedEmail("info@crawllaw.example", "info@crawllaw.example",
                           "mailto", "contact", 1.0, "general_business"),
            ExtractedEmail("jane.doe@crawllaw.example", "jane.doe@crawllaw.example",
                           "mailto", "attorney", 1.0, "named_professional"),
        ],
    )

    def validate(address):
        if address.startswith("unresolved@"):
            return SimpleNamespace(syntax_status="valid", dns_status="unknown", mx_status="unknown")
        return SimpleNamespace(syntax_status="valid", dns_status="resolved", mx_status="mx_found")

    monkeypatch.setattr(crawler, "validate_business_email", validate)

    result = crawler.crawl_verified_domain(db_session, domain)

    assert result["emails"] == 1
    assert {
        email.normalized_email: (email.syntax_status, email.dns_status, email.mx_status)
        for email in db_session.query(Email).all()
    } == {
        "info@crawllaw.example": ("valid", "resolved", "mx_found"),
    }
    rows = db_session.execute(_email_observation_statement()).all()
    assert len(rows) == 1
    assert rows[0][0].normalized_email == "info@crawllaw.example"



def test_crawler_stops_after_first_mx_verified_contact_without_sitemap_or_extra_dns(
    db_session, monkeypatch
):
    from app import crawler
    from app.extraction import ExtractedEmail
    from app.models import CrawlUrl, Domain, Email, EmailObservation, Firm

    firm = Firm(
        name="Fast Contact Law",
        normalized_name="fast contact law",
        identity_key="test:fast-contact-law",
    )
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id,
        domain="fastcontactlaw.example",
        registrable_domain="fastcontactlaw.example",
        website_url="https://fastcontactlaw.example/",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.commit()

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class AllowRobots:
        def can_fetch(self, _agent, _url):
            return True

    monkeypatch.setattr(crawler.httpx, "Client", FakeClient)
    monkeypatch.setattr(crawler, "_robots", lambda *_args: AllowRobots())
    monkeypatch.setattr(
        crawler,
        "_common_contact_urls",
        lambda *_args: [
            "https://fastcontactlaw.example/contact",
            "https://fastcontactlaw.example/attorneys",
        ],
    )
    sitemap_calls = []
    monkeypatch.setattr(
        crawler,
        "_sitemap_urls",
        lambda *_args: sitemap_calls.append(True) or [],
    )
    fetched = []
    monkeypatch.setattr(
        crawler,
        "_get_limited",
        lambda _client, url, _limit: (
            fetched.append(url)
            or SimpleNamespace(
                status_code=200,
                url=url,
                headers={"content-type": "text/html"},
                content=b"<html><body>Contact</body></html>",
                text="<html><body>Contact</body></html>",
            )
        ),
    )
    monkeypatch.setattr(crawler.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(crawler.settings, "crawl_fast_page_limit", 4)

    def candidates_for_page(_document, page_url, *_args):
        if not page_url.endswith("/contact"):
            return []
        return [
            ExtractedEmail(
                "jane.doe@fastcontactlaw.example",
                "jane.doe@fastcontactlaw.example",
                "mailto",
                "Attorney",
                1.0,
                "named_professional",
            ),
            ExtractedEmail(
                "info@fastcontactlaw.example",
                "info@fastcontactlaw.example",
                "mailto",
                "Contact",
                1.0,
                "general_business",
            ),
        ]

    monkeypatch.setattr(crawler, "extract_emails", candidates_for_page)
    validations = []

    def validate(address):
        validations.append(address)
        return SimpleNamespace(syntax_status="valid", dns_status="resolved", mx_status="mx_found")

    monkeypatch.setattr(crawler, "validate_business_email", validate)

    result = crawler.crawl_verified_domain(db_session, domain)

    assert result["pages"] == 2
    assert result["emails"] == 1
    assert result["stopped_after_verified_email"] is True
    assert fetched == [
        "https://fastcontactlaw.example/",
        "https://fastcontactlaw.example/contact",
    ]
    assert sitemap_calls == []
    assert validations == ["info@fastcontactlaw.example"]
    assert db_session.query(Email).count() == 1
    assert db_session.query(EmailObservation).count() == 1
    remaining = db_session.query(CrawlUrl).filter_by(domain_id=domain.id).all()
    assert all(row.status in {"completed", "skipped"} for row in remaining)


def test_sitemap_is_deferred_until_fast_pages_do_not_find_an_email(db_session, monkeypatch):
    from app import crawler
    from app.models import CrawlUrl, Domain, Firm

    firm = Firm(
        name="Sitemap Fallback Law",
        normalized_name="sitemap fallback law",
        identity_key="test:sitemap-fallback-law",
    )
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id,
        domain="sitemapfallback.example",
        registrable_domain="sitemapfallback.example",
        website_url="https://sitemapfallback.example/",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.commit()

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class AllowRobots:
        def can_fetch(self, _agent, _url):
            return True

    monkeypatch.setattr(crawler.httpx, "Client", FakeClient)
    monkeypatch.setattr(crawler, "_robots", lambda *_args: AllowRobots())
    monkeypatch.setattr(crawler, "_common_contact_urls", lambda *_args: [])
    sitemap_calls = []
    monkeypatch.setattr(
        crawler,
        "_sitemap_urls",
        lambda *_args: sitemap_calls.append(True)
        or ["https://sitemapfallback.example/contact"],
    )
    fetched = []
    monkeypatch.setattr(
        crawler,
        "_get_limited",
        lambda _client, url, _limit: (
            fetched.append(url)
            or SimpleNamespace(
                status_code=200,
                url=url,
                headers={"content-type": "text/html"},
                content=b"<html><body>No public email here</body></html>",
                text="<html><body>No public email here</body></html>",
            )
        ),
    )
    monkeypatch.setattr(crawler.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(crawler.settings, "crawl_fast_page_limit", 1)
    monkeypatch.setattr(crawler, "extract_emails", lambda *_args: [])

    result = crawler.crawl_verified_domain(db_session, domain)

    assert result["emails"] == 0
    assert sitemap_calls == [True]
    assert fetched == [
        "https://sitemapfallback.example/",
        "https://sitemapfallback.example/contact",
    ]
    assert db_session.query(CrawlUrl).filter_by(
        domain_id=domain.id, status="queued"
    ).count() == 0


def test_existing_verified_site_contact_skips_all_network_requests(db_session, monkeypatch):
    from app import crawler

    firm, domain, page = _site(db_session, "Existing Contact Law", "existing-contact.example")
    _observation(
        db_session,
        firm,
        domain,
        page,
        "info@existing-contact.example",
        "general_business",
    )
    db_session.commit()

    def unexpected_network_call(*_args, **_kwargs):
        raise AssertionError("A site with a verified contact must not be crawled again")

    monkeypatch.setattr(crawler.httpx, "Client", unexpected_network_call)

    result = crawler.crawl_verified_domain(db_session, domain)

    assert result["pages"] == 0
    assert result["emails"] == 1
    assert result["already_had_verified_email"] is True
    assert result["duration_seconds"] < 1.0


def test_clean_url_excludes_static_assets_but_keeps_public_pdfs():
    from app.crawler import _clean_url

    blocked_suffixes = (
        ".webp", ".svg", ".avif", ".css", ".js", ".mjs",
        ".woff2", ".ttf", ".mp4", ".webm", ".mp3",
        ".jpg", ".png", ".zip", ".docx",
    )
    for suffix in blocked_suffixes:
        assert _clean_url(f"https://example.com/assets/file{suffix}") is None

    assert _clean_url("https://example.com/contact.pdf") == "https://example.com/contact.pdf"
    assert _clean_url("https://example.com/contact") == "https://example.com/contact"


def test_crawler_skips_already_queued_static_assets_without_fetching_them(db_session, monkeypatch):
    from app import crawler
    from app.models import CrawlUrl, Domain, Firm

    firm = Firm(
        name="Static Asset Law",
        normalized_name="static asset law",
        identity_key="test:static-asset-law",
    )
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id,
        domain="staticassetlaw.example",
        registrable_domain="staticassetlaw.example",
        website_url="https://staticassetlaw.example/",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    media = CrawlUrl(
        domain_id=domain.id,
        url="https://staticassetlaw.example/wp-content/uploads/team.webp",
        depth=2,
        priority=200,
        status="queued",
    )
    contact = CrawlUrl(
        domain_id=domain.id,
        url="https://staticassetlaw.example/contact",
        depth=1,
        priority=100,
        status="queued",
    )
    db_session.add_all([media, contact])
    db_session.commit()

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class AllowRobots:
        def can_fetch(self, _agent, _url):
            return True

    fetched = []
    monkeypatch.setattr(crawler.httpx, "Client", FakeClient)
    monkeypatch.setattr(crawler, "_robots", lambda *_args: AllowRobots())
    monkeypatch.setattr(crawler, "_common_contact_urls", lambda *_args: [])
    monkeypatch.setattr(crawler, "_sitemap_urls", lambda *_args: [])
    monkeypatch.setattr(crawler.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        crawler,
        "_get_limited",
        lambda _client, url, _limit: (
            fetched.append(url)
            or SimpleNamespace(
                status_code=200,
                url=url,
                headers={"content-type": "text/html"},
                content=b"<html><body>No published email</body></html>",
                text="<html><body>No published email</body></html>",
            )
        ),
    )
    monkeypatch.setattr(crawler, "extract_emails", lambda *_args: [])

    result = crawler.crawl_verified_domain(db_session, domain)

    assert fetched == [
        "https://staticassetlaw.example/",
        "https://staticassetlaw.example/contact",
    ]
    assert result["page_requests"] == 2
    assert result["pages"] == 2
    db_session.refresh(media)
    assert media.status == "skipped"
    assert media.last_error == "Non-page static asset URL excluded from crawling"


def test_site_page_request_budget_stops_low_signal_crawl_and_skips_pending_urls(
    db_session, monkeypatch
):
    from app import crawler
    from app.models import CrawlUrl, Domain, Firm

    firm = Firm(
        name="Budget Contact Law",
        normalized_name="budget contact law",
        identity_key="test:budget-contact-law",
    )
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id,
        domain="budgetcontact.example",
        registrable_domain="budgetcontact.example",
        website_url="https://budgetcontact.example/",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    pending = CrawlUrl(
        domain_id=domain.id,
        url="https://budgetcontact.example/news/post",
        depth=1,
        priority=10,
        status="queued",
    )
    db_session.add(pending)
    db_session.commit()

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class AllowRobots:
        def can_fetch(self, _agent, _url):
            return True

    monkeypatch.setattr(crawler.httpx, "Client", FakeClient)
    monkeypatch.setattr(crawler, "_robots", lambda *_args: AllowRobots())
    monkeypatch.setattr(crawler, "_common_contact_urls", lambda *_args: [])
    monkeypatch.setattr(crawler, "_sitemap_urls", lambda *_args: [])
    monkeypatch.setattr(crawler.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(crawler.settings, "crawl_fast_page_limit", 99)
    monkeypatch.setattr(crawler.settings, "crawl_max_page_requests_per_site", 1)
    fetched = []

    def get_page(_client, url, _limit):
        fetched.append(url)
        return SimpleNamespace(
            status_code=200,
            url=url,
            headers={"content-type": "text/html"},
            content=b"<html><body>No public contact address</body></html>",
            text="<html><body>No public contact address</body></html>",
        )

    monkeypatch.setattr(crawler, "_get_limited", get_page)
    monkeypatch.setattr(crawler, "extract_emails", lambda *_args: [])

    result = crawler.crawl_verified_domain(db_session, domain)

    assert fetched == ["https://budgetcontact.example/"]
    assert result["page_requests"] == 1
    assert result["page_request_budget_reached"] is True
    db_session.refresh(pending)
    assert pending.status == "skipped"
    assert pending.last_error == "Per-website page-request budget exhausted"


def test_sitemap_filter_keeps_only_contact_and_firm_profile_pages():
    from app.crawler import _is_high_signal_sitemap_url

    assert _is_high_signal_sitemap_url("https://example.com/contact-us/")
    assert _is_high_signal_sitemap_url("https://example.com/our-attorneys/jane-doe/")
    assert not _is_high_signal_sitemap_url("https://example.com/blog/new-york-law-update/")
    assert not _is_high_signal_sitemap_url("https://example.com/criminal-defense-lawyer/")
