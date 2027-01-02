from app.extraction import extract_emails
def test_extracts_mailto_visible_and_obfuscated():
    html="""<html><body><a href="mailto:Info@FirmExample.com">Email office</a>
    <footer>contact@firmexample.com and intake [at] firmexample [dot] com</footer></body></html>"""
    found={x.normalized_email:x for x in extract_emails(html,"https://firmexample.com/contact")}
    assert "info@firmexample.com" in found
    assert "contact@firmexample.com" in found
    assert "intake@firmexample.com" in found
    assert found["info@firmexample.com"].extraction_method=="mailto"



def test_extracts_email_from_data_attributes_and_html_source():
    html = """
    <div data-email="contact@firmexample.com" aria-label="Email intake@firmexample.com"></div>
    <script type="application/ld+json">{"@type":"Organization","email":"office@firmexample.com"}</script>
    """
    found = {item.normalized_email: item for item in extract_emails(html)}
    assert "contact@firmexample.com" in found
    assert "intake@firmexample.com" in found
    assert "office@firmexample.com" in found


def test_extracts_cloudflare_obfuscated_email():
    email = "contact@firmexample.com"
    key = 0x42
    encoded = bytes([key, *(ord(char) ^ key for char in email)]).hex()
    found = {
        item.normalized_email: item
        for item in extract_emails(f'<a class="__cf_email__" data-cfemail="{encoded}">email</a>')
    }
    assert email in found
    assert found[email].extraction_method == "cloudflare_obfuscation"



def test_rejects_image_assets_malformed_domains_and_platform_telemetry():
    html = """
    <img src="/images/affiliation@2x.jpg">
    <img src="/images/chosen-sprite@2x.png">
    <div>contact@khashmatilaw.comlocation</div>
    <script>window.sentry = "18d2f96d279149989b95faf0a4b41882@sentry-next.wixpress.com";</script>
    <footer>office@realfirm.com</footer>
    """
    found = {item.normalized_email for item in extract_emails(html)}
    assert found == {"office@realfirm.com"}


def test_valid_contact_attributes_and_obfuscation_are_still_extracted():
    html = """
    <div data-email="contact@realfirm.com"></div>
    <footer>intake [at] realfirm [dot] com</footer>
    <div data-email="ticket@sentry.io"></div>
    """
    found = {item.normalized_email for item in extract_emails(html)}
    assert found == {"contact@realfirm.com", "intake@realfirm.com"}


def test_mx_validation_is_cached_by_domain(monkeypatch):
    from types import SimpleNamespace
    from app import validation

    validation.clear_validation_cache()
    calls = []

    class FakeResolver:
        lifetime = None
        timeout = None

        def resolve(self, domain, record_type):
            calls.append((domain, record_type))
            if record_type == "MX":
                return [SimpleNamespace(exchange="mx1.example.com.")]
            raise AssertionError("A/AAAA lookup should not be necessary")

    monkeypatch.setattr(validation.dns.resolver, "Resolver", FakeResolver)
    first = validation.validate_business_email("one@realfirm.com")
    second = validation.validate_business_email("two@realfirm.com")
    assert first.mx_status == second.mx_status == "mx_found"
    assert calls == [("realfirm.com", "MX")]
    validation.clear_validation_cache()


def test_email_export_filters_no_mx_and_platform_telemetry(db_session):
    from app.main import _email_observation_statement
    from app.models import CrawledPage, Domain, Email, EmailObservation, Firm

    firm = Firm(name="Test Law Firm", normalized_name="test law firm", identity_key="test:email-filter")
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id, domain="testfirm.example", registrable_domain="testfirm.example",
        website_url="https://testfirm.example", discovery_source="test", verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    page = CrawledPage(
        domain_id=domain.id, url="https://testfirm.example/contact",
        http_status=200, content_type="text/html",
    )
    db_session.add(page)
    db_session.flush()
    emails = [
        Email(normalized_email="office@testfirm.example", syntax_status="valid", dns_status="resolved", mx_status="mx_found"),
        Email(normalized_email="image@2x.jpg", syntax_status="valid", dns_status="unknown", mx_status="unknown"),
        Email(normalized_email="ticket@sentry.io", syntax_status="valid", dns_status="resolved", mx_status="mx_found"),
    ]
    db_session.add_all(emails)
    db_session.flush()
    for email in emails:
        db_session.add(EmailObservation(
            email_id=email.id, firm_id=firm.id, domain_id=domain.id, page_id=page.id,
            source_url=page.url, original_representation=email.normalized_email,
            extraction_method="visible_text",
        ))
    db_session.commit()
    rows = db_session.execute(_email_observation_statement()).all()
    assert [row[0].normalized_email for row in rows] == ["office@testfirm.example"]


def test_verified_domain_refresh_requeues_completed_pages(db_session):
    from app.worker import refresh_verified_domain_crawls
    from app.models import CrawlJob, CrawlUrl, Domain, Firm

    firm = Firm(name="Refresh Law Firm", normalized_name="refresh law firm", identity_key="test:refresh-law")
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id, domain="refreshlaw.example", registrable_domain="refreshlaw.example",
        website_url="https://refreshlaw.example", discovery_source="test", verification_status="verified",
    )
    db_session.add(domain)
    db_session.flush()
    db_session.add(CrawlUrl(domain_id=domain.id, url="https://refreshlaw.example/contact", depth=1, status="completed"))
    db_session.commit()

    result = refresh_verified_domain_crawls(db_session)
    assert result["domains_checked"] == 1
    assert result["crawl_jobs_queued"] == 1
    assert db_session.query(CrawlUrl).filter_by(status="queued").count() == 1
    assert db_session.query(CrawlJob).filter_by(domain_id=domain.id, status="queued").count() == 1
