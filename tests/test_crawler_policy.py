from app.crawler import _clean_url,_same_site
def test_only_same_verified_registrable_domain():
    assert _same_site("https://www.firm.com/contact","firm.com")
    assert not _same_site("https://other.com/contact","firm.com")
def test_url_cleaning_drops_query_and_fragments():
    assert _clean_url("https://firm.com/contact?utm_source=x#team")=="https://firm.com/contact"
    assert _clean_url("https://firm.com/file.pdf") is None
