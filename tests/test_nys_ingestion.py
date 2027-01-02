from sqlalchemy import select

from app.ingestion import _persist_batch, _persist_nys_batch
from app.models import Attorney, CrawlJob, Domain, Firm, SourceImport, SourceRecord


def _row(registration_number, first_name, last_name):
    return {
        "registration_number": registration_number,
        "first_name": first_name,
        "middle_name": "",
        "last_name": last_name,
        "suffix": "",
        "company_name": "Smith & Jones LLP",
        "street_1": "100 Main Street",
        "street_2": "Suite 400",
        "city": "New York",
        "state": "NY",
        "zip": "10001",
        "phone_number": "(212) 555-0100",
        "country": "UNITED STATES OF AMERICA",
        "county": "New York",
        "status": "Currently registered",
    }


def test_nys_batch_groups_attorneys_by_office_and_is_repeat_safe(db_session):
    source = SourceImport(
        source_name="nys_attorney_registrations",
        file_name="nys.csv",
        file_path="/tmp/nys.csv",
        file_format="csv",
        status="processing",
    )
    db_session.add(source)
    db_session.flush()

    valid, inserted = _persist_nys_batch(
        db_session,
        source,
        [
            (1, _row("1111111", "Alex", "Smith")),
            (2, _row("2222222", "Jamie", "Jones")),
            (3, _row("3333333", "Taylor", "Brown") | {"state": "NJ"}),
        ],
    )
    db_session.commit()

    assert valid == 2
    assert inserted == 1
    firms = db_session.scalars(select(Firm)).all()
    assert len(firms) == 1
    assert firms[0].name == "Smith & Jones LLP"
    attorneys = db_session.scalars(select(Attorney)).all()
    source_records = db_session.scalars(select(SourceRecord)).all()
    assert len(attorneys) == 2
    assert len(source_records) == 2
    source_by_id = {record.id: record for record in source_records}
    assert all(attorney.source_record_id in source_by_id for attorney in attorneys)
    assert {
        source_by_id[attorney.source_record_id].raw_record["registration_number"]
        for attorney in attorneys
    } == {"1111111", "2222222"}

    valid_again, inserted_again = _persist_nys_batch(
        db_session,
        source,
        [(4, _row("4444444", "Morgan", "Smith"))],
    )
    db_session.commit()

    assert valid_again == 1
    assert inserted_again == 0
    assert len(db_session.scalars(select(Firm)).all()) == 1
    assert len(db_session.scalars(select(Attorney)).all()) == 3
    assert len(db_session.scalars(select(SourceRecord)).all()) == 3


def test_uploaded_domain_column_is_automatically_verified_and_crawled(db_session):
    source = SourceImport(
        source_name="user_upload",
        file_name="firms.csv",
        file_path="/tmp/firms.csv",
        file_format="csv",
        status="processing",
    )
    db_session.add(source)
    db_session.flush()

    valid, inserted = _persist_batch(
        db_session,
        source,
        [(1, {"firm_name": "Example Legal Group", "city": "New York", "state": "NY", "domain": "examplelegalgroup.com"})],
    )
    db_session.commit()

    firm = db_session.query(Firm).one()
    domain = db_session.query(Domain).one()
    crawl = db_session.query(CrawlJob).filter_by(job_type="crawl", domain_id=domain.id).one()
    assert (valid, inserted) == (1, 1)
    assert firm.website_url == "https://examplelegalgroup.com/"
    assert domain.registrable_domain == "examplelegalgroup.com"
    assert domain.verification_status == "verified"
    assert crawl.status == "queued"
