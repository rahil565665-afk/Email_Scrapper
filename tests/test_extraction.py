from app.extraction import extract_emails
def test_extracts_mailto_visible_and_obfuscated():
    html="""<html><body><a href="mailto:Info@FirmExample.com">Email office</a>
    <footer>contact@firmexample.com and intake [at] firmexample [dot] com</footer></body></html>"""
    found={x.normalized_email:x for x in extract_emails(html,"https://firmexample.com/contact")}
    assert "info@firmexample.com" in found
    assert "contact@firmexample.com" in found
    assert "intake@firmexample.com" in found
    assert found["info@firmexample.com"].extraction_method=="mailto"
