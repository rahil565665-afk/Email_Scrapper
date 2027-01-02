from app.validation import validate_business_email
def test_invalid_syntax_is_separate_from_dns():
    result=validate_business_email("not-an-email")
    assert result.syntax_status=="invalid_syntax"



def test_crawler_retries_old_inconclusive_email_validation(monkeypatch):
    from types import SimpleNamespace
    from app import crawler

    email = SimpleNamespace(
        normalized_email="contact@lawfirm.example",
        syntax_status="valid",
        dns_status="unknown",
        mx_status="unknown",
    )
    monkeypatch.setattr(
        crawler,
        "validate_business_email",
        lambda _address: SimpleNamespace(
            syntax_status="valid",
            dns_status="resolved",
            mx_status="mx_found",
        ),
    )

    assert crawler._refresh_email_validation_if_needed(email) is True
    assert email.dns_status == "resolved"
    assert email.mx_status == "mx_found"


def test_transient_revalidation_does_not_downgrade_saved_email_status(monkeypatch):
    from types import SimpleNamespace
    from app import crawler

    email = SimpleNamespace(
        normalized_email="contact@lawfirm.example",
        syntax_status="valid",
        dns_status="unknown",
        mx_status="unknown",
    )
    monkeypatch.setattr(
        crawler,
        "validate_business_email",
        lambda _address: SimpleNamespace(
            syntax_status="valid",
            dns_status="unknown",
            mx_status="unknown",
        ),
    )

    assert crawler._refresh_email_validation_if_needed(email) is False
    assert email.dns_status == "unknown"
    assert email.mx_status == "unknown"


def test_mixed_null_and_real_mx_records_keep_the_real_mail_route(monkeypatch):
    from types import SimpleNamespace
    from app import validation

    validation.clear_validation_cache()

    class FakeResolver:
        lifetime = None
        timeout = None

        def resolve(self, domain, record_type):
            assert record_type == "MX"
            return [
                SimpleNamespace(exchange=".", preference=0),
                SimpleNamespace(exchange="mx1.example.com.", preference=10),
            ]

    monkeypatch.setattr(validation.dns.resolver, "Resolver", FakeResolver)
    result = validation.validate_business_email("contact@mixed-mx-law.com")

    assert result.syntax_status == "valid"
    assert result.dns_status == "resolved"
    assert result.mx_status == "mx_found"
    validation.clear_validation_cache()


def test_single_null_mx_record_is_not_a_deliverable_mail_route(monkeypatch):
    from types import SimpleNamespace
    from app import validation

    validation.clear_validation_cache()

    class FakeResolver:
        lifetime = None
        timeout = None

        def resolve(self, domain, record_type):
            assert record_type == "MX"
            return [SimpleNamespace(exchange=".", preference=0)]

    monkeypatch.setattr(validation.dns.resolver, "Resolver", FakeResolver)
    result = validation.validate_business_email("contact@null-mx-law.com")

    assert result.syntax_status == "valid"
    assert result.dns_status == "resolved"
    assert result.mx_status == "null_mx"
    validation.clear_validation_cache()
