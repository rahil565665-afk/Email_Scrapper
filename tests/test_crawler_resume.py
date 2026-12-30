from app.models import CrawlUrl,Domain
def test_crawl_url_model_persists_progress(db_session):
    from app.models import Firm
    firm=Firm(name="Example Law",normalized_name="example law",identity_key="example:tx:1")
    db_session.add(firm); db_session.flush()
    domain=Domain(firm_id=firm.id,domain="example.com",registrable_domain="example.com",
                  website_url="https://example.com",discovery_source="test",confidence_score=100,
                  verification_status="verified")
    db_session.add(domain); db_session.flush()
    row=CrawlUrl(domain_id=domain.id,url="https://example.com/contact",depth=1,status="completed")
    db_session.add(row); db_session.commit()
    assert db_session.query(CrawlUrl).filter_by(status="completed").count()==1
