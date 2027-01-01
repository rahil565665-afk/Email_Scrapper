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
    <script>window.publicContact = "office@firmexample.com";</script>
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
