from app.crawler import _clean_url,_same_site
def test_only_same_verified_registrable_domain():
    assert _same_site("https://www.firm.com/contact","firm.com")
    assert not _same_site("https://other.com/contact","firm.com")
def test_url_cleaning_drops_query_and_fragments():
    assert _clean_url("https://firm.com/contact?utm_source=x#team")=="https://firm.com/contact"
    assert _clean_url("https://firm.com/file.pdf") == "https://firm.com/file.pdf"


def test_request_guard_rejects_private_dns_targets(monkeypatch):
    import httpx
    import pytest
    from app.crawler import CrawlError, _assert_safe_request_target

    monkeypatch.setattr(
        "app.crawler.socket.getaddrinfo",
        lambda host, port, type: [(None, None, None, None, ("10.0.0.5", port))],
    )
    with pytest.raises(CrawlError, match="non-public IP"):
        _assert_safe_request_target(httpx.Request("GET", "https://firm.com"), "firm.com")


def test_request_guard_allows_public_same_site_target(monkeypatch):
    import httpx
    from app.crawler import _assert_safe_request_target

    monkeypatch.setattr(
        "app.crawler.socket.getaddrinfo",
        lambda host, port, type: [(None, None, None, None, ("93.184.216.34", port))],
    )
    _assert_safe_request_target(httpx.Request("GET", "https://www.firm.com/contact"), "firm.com")


def test_request_guard_rejects_external_redirect_before_request(monkeypatch):
    import httpx
    import pytest
    from app.crawler import CrawlError, _assert_safe_request_target

    with pytest.raises(CrawlError, match="outside the verified firm domain"):
        _assert_safe_request_target(httpx.Request("GET", "https://other.example/contact"), "firm.com")

def test_missing_robots_txt_allows_public_crawl():
    from app.crawler import _robots

    class Response:
        status_code = 404
        text = ""

    class Client:
        def get(self, _url):
            return Response()

    parser = _robots(Client(), "https://firm.example/")
    assert parser.can_fetch("LawFirmResearchBot/1.0", "https://firm.example/")
    assert parser.can_fetch("LawFirmResearchBot/1.0", "https://firm.example/contact")


def test_forbidden_robots_txt_still_blocks_crawl():
    import pytest
    from app.crawler import CrawlError, _robots

    class Response:
        status_code = 403
        text = ""

    class Client:
        def get(self, _url):
            return Response()

    with pytest.raises(CrawlError, match="robots.txt access restricted"):
        _robots(Client(), "https://firm.example/")


def test_robots_txt_rules_are_still_respected():
    from app.crawler import _robots

    class Response:
        status_code = 200
        text = "User-agent: *\nDisallow: /private"

    class Client:
        def get(self, _url):
            return Response()

    parser = _robots(Client(), "https://firm.example/")
    assert parser.can_fetch("LawFirmResearchBot/1.0", "https://firm.example/contact")
    assert not parser.can_fetch("LawFirmResearchBot/1.0", "https://firm.example/private")



def test_pdf_text_extraction_is_page_bounded(monkeypatch):
    from types import SimpleNamespace
    from app import crawler

    class FakePdfReader:
        def __init__(self, _stream, strict=False):
            self.pages = [
                SimpleNamespace(extract_text=lambda: "contact@firmexample.com"),
                SimpleNamespace(extract_text=lambda: "office@firmexample.com"),
            ]

    monkeypatch.setattr(crawler, "PdfReader", FakePdfReader)
    monkeypatch.setattr(crawler.settings, "crawl_pdf_max_pages", 1)
    assert crawler._extract_pdf_text(b"fake-pdf") == "contact@firmexample.com"



def test_common_contact_paths_respect_robots_and_same_domain():
    from app.crawler import _common_contact_urls

    class Robots:
        def can_fetch(self, _agent, url):
            return not url.endswith("/people")

    urls = _common_contact_urls("https://firm.example/", "firm.example", Robots())
    assert "https://firm.example/contact" in urls
    assert "https://firm.example/attorneys" in urls
    assert "https://firm.example/people" not in urls
    assert all(url.startswith("https://firm.example/") for url in urls)



def test_crawl_marks_existing_urls_blocked_when_site_root_is_disallowed(db_session, monkeypatch):
    from app import crawler
    from app.models import CrawlUrl, Domain, Firm

    firm = Firm(
        name="Robots Law Firm",
        normalized_name="robots law firm",
        identity_key="test:robots-root-block",
    )
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id,
        domain="robots.example",
        registrable_domain="robots.example",
        website_url="https://robots.example",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    queued = CrawlUrl(
        domain_id=domain.id,
        url="https://robots.example/contact",
        depth=1,
        status="queued",
    )
    db_session.add(queued)
    db_session.commit()

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class BlockRobots:
        def can_fetch(self, _agent, _url):
            return False

    monkeypatch.setattr(crawler.httpx, "Client", FakeClient)
    monkeypatch.setattr(crawler, "_robots", lambda _client, _root: BlockRobots())

    result = crawler.crawl_verified_domain(db_session, domain)

    assert result["blocked"] is True
    assert db_session.get(CrawlUrl, queued.id).status == "blocked"


def test_candidate_probe_marks_http_429_as_retryable(monkeypatch):
    from types import SimpleNamespace
    from app import crawler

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
    monkeypatch.setattr(crawler, "_robots", lambda _client, _root: AllowRobots())
    monkeypatch.setattr(
        crawler,
        "_get_limited",
        lambda *_args: SimpleNamespace(
            status_code=429,
            headers={"Retry-After": "30"},
            url="https://firm.example",
            text="",
        ),
    )

    result = crawler.inspect_candidate_website("https://firm.example")

    assert result["pages"] == 0
    assert result["retryable"] is True
    assert result["error_category"] == "http_429"



def test_single_page_blocks_and_oversize_do_not_abort_remaining_site_crawl(db_session, monkeypatch):
    from types import SimpleNamespace
    from app import crawler
    from app.models import CrawlUrl, Domain, Firm

    firm = Firm(
        name="Page Recovery Law Firm",
        normalized_name="page recovery law firm",
        identity_key="test:page-recovery-crawl",
    )
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id,
        domain="pagerecovery.example",
        registrable_domain="pagerecovery.example",
        website_url="https://pagerecovery.example",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    rows = [
        CrawlUrl(
            domain_id=domain.id,
            url=f"https://pagerecovery.example/{path}",
            depth=1,
            priority=priority,
            status="queued",
        )
        for path, priority in (("blocked", 100), ("oversized", 90), ("contact", 80))
    ]
    db_session.add_all(rows)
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

    def fake_get(_client, url, _limit):
        if url.endswith("/blocked"):
            return SimpleNamespace(
                status_code=403,
                url=url,
                headers={"content-type": "text/html"},
                content=b"",
                text="",
            )
        if url.endswith("/oversized"):
            raise crawler.CrawlError("Response exceeded configured limit", False, category="response_too_large")
        return SimpleNamespace(
            status_code=200,
            url=url,
            headers={"content-type": "text/html"},
            content=b"<html><body>Contact</body></html>",
            text="<html><body>Contact</body></html>",
        )

    monkeypatch.setattr(crawler.httpx, "Client", FakeClient)
    monkeypatch.setattr(crawler, "_robots", lambda _client, _root: AllowRobots())
    monkeypatch.setattr(crawler, "_common_contact_urls", lambda *_args: [])
    monkeypatch.setattr(crawler, "_sitemap_urls", lambda *_args: [])
    monkeypatch.setattr(crawler, "_get_limited", fake_get)
    monkeypatch.setattr(crawler.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(crawler, "extract_emails", lambda *_args: [])

    result = crawler.crawl_verified_domain(db_session, domain)

    assert result["pages"] == 2
    assert db_session.get(CrawlUrl, rows[0].id).status == "blocked"
    assert db_session.get(CrawlUrl, rows[1].id).status == "skipped"
    assert db_session.get(CrawlUrl, rows[2].id).status == "completed"


def test_contact_and_about_pages_rank_ahead_of_attorney_bios():
    from app.crawler import _crawl_link_priority

    contact = _crawl_link_priority("https://firm.example/contact", "Contact")
    about = _crawl_link_priority("https://firm.example/about-us", "About our firm")
    directory = _crawl_link_priority("https://firm.example/attorneys", "Attorneys")
    bio = _crawl_link_priority("https://firm.example/attorneys/jane-doe", "Jane Doe")

    assert contact > about > directory > bio
    assert _crawl_link_priority("https://firm.example/news/latest", "News") == 0


def test_one_page_network_failure_does_not_block_other_contact_pages(db_session, monkeypatch):
    from types import SimpleNamespace
    from app import crawler
    from app.models import CrawlUrl, Domain, Firm

    firm = Firm(
        name="Network Recovery Law Firm",
        normalized_name="network recovery law firm",
        identity_key="test:network-recovery-crawl",
    )
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id,
        domain="networkrecovery.example",
        registrable_domain="networkrecovery.example",
        website_url="https://networkrecovery.example",
        discovery_source="test",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    flaky = CrawlUrl(
        domain_id=domain.id,
        url="https://networkrecovery.example/flaky",
        depth=1,
        priority=180,
        status="queued",
    )
    contact = CrawlUrl(
        domain_id=domain.id,
        url="https://networkrecovery.example/contact",
        depth=1,
        priority=170,
        status="queued",
    )
    db_session.add_all([flaky, contact])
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

    def fake_get(_client, url, _limit):
        if url.endswith("/flaky"):
            raise crawler.httpx.ConnectError("simulated timeout")
        html = "<html><body>Firm contact page</body></html>"
        return SimpleNamespace(
            status_code=200,
            url=url,
            headers={"content-type": "text/html"},
            content=html.encode(),
            text=html,
        )

    monkeypatch.setattr(crawler.httpx, "Client", FakeClient)
    monkeypatch.setattr(crawler, "_robots", lambda _client, _root: AllowRobots())
    monkeypatch.setattr(crawler, "_common_contact_urls", lambda *_args: [])
    monkeypatch.setattr(crawler, "_sitemap_urls", lambda *_args: [])
    monkeypatch.setattr(crawler, "_get_limited", fake_get)
    monkeypatch.setattr(crawler.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(crawler, "extract_emails", lambda *_args: [])

    result = crawler.crawl_verified_domain(db_session, domain)

    assert result["pages"] == 2
    assert db_session.get(CrawlUrl, flaky.id).status == "failed"
    assert db_session.get(CrawlUrl, contact.id).status == "completed"
