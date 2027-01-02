from app.main import _email_observation_statement
from app.models import CrawledPage, Domain, Email, EmailObservation, Firm


def _firm(db, name, identity):
    firm = Firm(
        name=name,
        normalized_name=name.casefold(),
        identity_key=identity,
        city="New York",
        state="NY",
    )
    db.add(firm)
    db.flush()
    domain = Domain(
        firm_id=firm.id,
        domain=f"{identity}.example",
        registrable_domain=f"{identity}.example",
        website_url=f"https://{identity}.example",
        discovery_source="test",
        verification_status="verified",
    )
    db.add(domain)
    db.flush()
    return firm, domain


def _page(db, domain, path):
    page = CrawledPage(
        domain_id=domain.id,
        url=f"https://{domain.registrable_domain}/{path}",
        http_status=200,
        content_type="text/html",
    )
    db.add(page)
    db.flush()
    return page


def test_email_query_returns_one_row_per_firm_email_pair(db_session):
    firm, domain = _firm(db_session, "Smith Law", "smith-law")
    first_page = _page(db_session, domain, "contact")
    second_page = _page(db_session, domain, "attorneys")
    shared_email = Email(
        normalized_email="info@smith-law.example",
        syntax_status="valid",
        dns_status="resolved",
        mx_status="mx_found",
    )
    db_session.add(shared_email)
    db_session.flush()

    db_session.add_all(
        [
            EmailObservation(
                email_id=shared_email.id,
                firm_id=firm.id,
                domain_id=domain.id,
                page_id=first_page.id,
                source_url=first_page.url,
                original_representation="info@smith-law.example",
                extraction_method="mailto",
                email_category="general_business",
            ),
            EmailObservation(
                email_id=shared_email.id,
                firm_id=firm.id,
                domain_id=domain.id,
                page_id=second_page.id,
                source_url=second_page.url,
                original_representation="info@smith-law.example",
                extraction_method="visible_text",
                email_category="general_business",
            ),
        ]
    )
    db_session.commit()

    rows = db_session.execute(_email_observation_statement()).all()
    assert len(rows) == 1
    assert rows[0][0].normalized_email == "info@smith-law.example"
    assert rows[0][2].name == "Smith Law"


def test_same_email_can_remain_associated_with_two_distinct_firms(db_session):
    firm_a, domain_a = _firm(db_session, "Smith Law", "smith")
    firm_b, domain_b = _firm(db_session, "Jones Law", "jones")
    email = Email(
        normalized_email="office@shared.example",
        syntax_status="valid",
        dns_status="resolved",
        mx_status="mx_found",
    )
    db_session.add(email)
    db_session.flush()

    for firm, domain, path in (
        (firm_a, domain_a, "contact"),
        (firm_b, domain_b, "contact"),
    ):
        page = _page(db_session, domain, path)
        db_session.add(
            EmailObservation(
                email_id=email.id,
                firm_id=firm.id,
                domain_id=domain.id,
                page_id=page.id,
                source_url=page.url,
                original_representation="office@shared.example",
                extraction_method="mailto",
                email_category="general_business",
            )
        )
    db_session.commit()

    rows = db_session.execute(_email_observation_statement()).all()
    assert len(rows) == 2
    assert {row[2].name for row in rows} == {"Smith Law", "Jones Law"}



def test_csv_safe_cell_neutralizes_spreadsheet_formulas():
    from app.main import _csv_safe_cell

    assert _csv_safe_cell("=HYPERLINK(\"https://example.com\")") == "'=HYPERLINK(\"https://example.com\")"
    assert _csv_safe_cell("  +1+1") == "'  +1+1"
    assert _csv_safe_cell("@SUM(A1:A2)") == "'@SUM(A1:A2)"
    assert _csv_safe_cell("contact@lawfirm.com") == "contact@lawfirm.com"
    assert _csv_safe_cell(42) == 42



def test_streaming_csv_uses_independent_session_and_sanitizes_cells(tmp_path, monkeypatch):
    import asyncio
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app import main
    from app.models import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'stream-export-test.sqlite'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    try:
        with factory() as db_session:
            firm, domain = _firm(db_session, '=HYPERLINK("https://example.com")', "formula-firm")
            page = _page(db_session, domain, "contact")
            email = Email(
                normalized_email="contact@formula-firm.example",
                syntax_status="valid",
                dns_status="resolved",
                mx_status="mx_found",
            )
            db_session.add(email)
            db_session.flush()
            db_session.add(
                EmailObservation(
                    email_id=email.id,
                    firm_id=firm.id,
                    domain_id=domain.id,
                    page_id=page.id,
                    source_url=page.url,
                    original_representation=email.normalized_email,
                    extraction_method="mailto",
                    email_category="general_business",
                )
            )
            db_session.commit()

        monkeypatch.setattr(main, "SessionLocal", factory)
        response = main.export_csv()

        async def read_body():
            chunks = []
            async for chunk in response.body_iterator:
                chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode("utf-8"))
            return b"".join(chunks).decode("utf-8")

        body = asyncio.run(read_body())
        assert "firm_name,email,website" in body
        assert "'=HYPERLINK" in body
        assert "contact@formula-firm.example" in body
    finally:
        engine.dispose()



def test_dashboard_email_count_excludes_suppressed_addresses(db_session):
    from app import main
    from app.models import SuppressionEntry

    firm, domain = _firm(db_session, "Smith Law", "smith-law")
    page = _page(db_session, domain, "contact")
    first = Email(
        normalized_email="keep@smith-law.example",
        syntax_status="valid",
        dns_status="resolved",
        mx_status="mx_found",
    )
    suppressed = Email(
        normalized_email="remove@smith-law.example",
        syntax_status="valid",
        dns_status="resolved",
        mx_status="mx_found",
    )
    db_session.add_all([first, suppressed])
    db_session.flush()
    db_session.add_all(
        [
            EmailObservation(
                email_id=email.id,
                firm_id=firm.id,
                domain_id=domain.id,
                page_id=page.id,
                source_url=page.url,
                original_representation=email.normalized_email,
                extraction_method="mailto",
                email_category="general_business",
            )
            for email in (first, suppressed)
        ]
    )
    db_session.add(SuppressionEntry(normalized_email=suppressed.normalized_email))
    db_session.commit()

    assert main.stats(db_session)["emails"] == 1
