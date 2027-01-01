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
