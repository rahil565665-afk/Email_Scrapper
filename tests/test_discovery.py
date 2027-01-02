from app.discovery import is_eligible_website_url, score_domain_candidate
def test_domain_candidate_requires_corrobating_evidence():
    firm={"name":"Acme Legal Group","city":"Dallas","state":"TX","address":"10 Main Street","phone":"2145550123"}
    good=score_domain_candidate(firm,{"name":"Acme Legal Group","website":"https://acmelegal.com","city":"Dallas","state":"TX","address":"10 Main St","phone":"2145550123"})
    assert good and good["score"]>=85 and good["auto_accept"]
    weak=score_domain_candidate(firm,{"name":"Acme Legal Group","website":"https://acmelegal-example.net"})
    assert weak and not weak["auto_accept"]



def test_lawyer_dot_com_directory_is_not_a_firm_owned_website():
    assert not is_eligible_website_url("https://www.lawyer.com/firm/example")
    assert not is_eligible_website_url("https://lawyer.com/")
    assert is_eligible_website_url("https://examplelawfirm.com/")
