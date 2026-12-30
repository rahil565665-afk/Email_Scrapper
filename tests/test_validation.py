from app.validation import validate_business_email
def test_invalid_syntax_is_separate_from_dns():
    result=validate_business_email("not-an-email")
    assert result.syntax_status=="invalid_syntax"
