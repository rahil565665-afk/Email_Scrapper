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
