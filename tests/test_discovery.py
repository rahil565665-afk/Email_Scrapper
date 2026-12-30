from app.discovery import score_domain_candidate
def test_domain_candidate_requires_corrobating_evidence():
    firm={"name":"Acme Legal Group","city":"Dallas","state":"TX","address":"10 Main Street","phone":"2145550123"}
    good=score_domain_candidate(firm,{"name":"Acme Legal Group","website":"https://acmelegal.com","city":"Dallas","state":"TX","address":"10 Main St","phone":"2145550123"})
    assert good and good["score"]>=85 and good["auto_accept"]
    weak=score_domain_candidate(firm,{"name":"Acme Legal Group","website":"https://acmelegal-example.net"})
    assert weak and not weak["auto_accept"]
