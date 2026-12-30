from app.normalize import normalize_name,normalize_phone,normalize_state,normalize_url,registrable_domain
def test_normalize_name_handles_suffix_and_punctuation():
    assert normalize_name("Smith & Jones, PLLC")=="smith and jones"
def test_phone_and_state():
    assert normalize_phone("+1 (214) 555-0123")=="2145550123"
    assert normalize_state("texas")=="TX"
def test_url_and_domain():
    assert normalize_url("example.com")=="https://example.com/"
    assert registrable_domain("https://www.example.com/contact")=="example.com"
