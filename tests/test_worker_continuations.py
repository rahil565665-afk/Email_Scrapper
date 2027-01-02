from types import SimpleNamespace

import pytest

from app.models import (
    CrawlUrl,
    CrawledPage,
    Domain,
    Email,
    EmailObservation,
    Firm,
)


def _site(db, suffix):
    firm = Firm(
        name=f"{suffix} Law Firm",
        normalized_name=f"{suffix} law firm",
        identity_key=f"test:continuation:{suffix}",
    )
    db.add(firm)
    db.flush()
    domain = Domain(
        firm_id=firm.id,
        domain=f"{suffix}.example",
        registrable_domain=f"{suffix}.example",
        website_url=f"https://{suffix}.example",
        discovery_source="test",
        verification_status="verified",
    )
    db.add(domain)
    db.flush()
    return firm, domain


def _add_qualified_contact(db, firm, domain, address):
    page = CrawledPage(
        domain_id=domain.id,
        url=f"https://{domain.domain}/contact",
        http_status=200,
        content_type="text/html",
    )
    email = Email(
        normalized_email=address,
        syntax_status="valid",
        dns_status="resolved",
        mx_status="mx_found",
    )
    db.add_all([page, email])
    db.flush()
    db.add(
        EmailObservation(
            email_id=email.id,
            firm_id=firm.id,
            domain_id=domain.id,
            page_id=page.id,
            source_url=page.url,
            original_representation=address,
            extraction_method="mailto",
            email_category="general_business",
        )
    )
    db.flush()


def test_existing_verified_email_fast_path_closes_stale_url_rows(db_session):
    from app.crawler import crawl_verified_domain

    firm, domain = _site(db_session, "already-qualified")
    _add_qualified_contact(db_session, firm, domain, "contact@already-qualified.example")
    queued = CrawlUrl(
        domain_id=domain.id,
        url="https://already-qualified.example/about",
        depth=1,
        status="queued",
    )
    db_session.add(queued)
    db_session.commit()

    result = crawl_verified_domain(db_session, domain)

    assert result["already_had_verified_email"] is True
    assert result["stopped_after_verified_email"] is True
    assert result["queued_urls_closed"] == 1
    assert db_session.get(CrawlUrl, queued.id).status == "skipped"
    assert db_session.get(Domain, domain.id).last_crawled_at is not None


@pytest.mark.parametrize(
    ("crawl_result", "expected_continuation"),
    [
        (
            {
                "pages": 0,
                "emails": 1,
                "stopped_after_verified_email": True,
                "already_had_verified_email": True,
            },
            False,
        ),
        ({"pages": 8, "emails": 0}, True),
    ],
)
def test_worker_only_continues_when_site_has_no_qualified_email(
    db_session, monkeypatch, crawl_result, expected_continuation
):
    from app import worker

    firm, domain = _site(db_session, "worker-continuation")
    queued = CrawlUrl(
        domain_id=domain.id,
        url="https://worker-continuation.example/contact",
        depth=1,
        status="queued",
    )
    db_session.add(queued)
    db_session.commit()

    monkeypatch.setattr(worker, "crawl_verified_domain", lambda *_args: crawl_result)
    enqueued = []
    monkeypatch.setattr(
        worker,
        "enqueue",
        lambda _db, key, job_type, **kwargs: enqueued.append((key, job_type, kwargs)),
    )

    result = worker.process_job(
        db_session,
        SimpleNamespace(job_type="crawl", domain_id=domain.id, id=9876),
    )

    assert result["continuation_queued"] is expected_continuation
    assert bool(enqueued) is expected_continuation
    if expected_continuation:
        assert enqueued[0][1] == "crawl"
        assert enqueued[0][2]["domain_id"] == domain.id


def test_refresh_skips_qualified_sites_but_requeues_unqualified_sites(
    db_session, monkeypatch
):
    from app.worker import refresh_verified_domain_crawls

    qualified_firm, qualified_domain = _site(db_session, "refresh-qualified")
    _add_qualified_contact(
        db_session,
        qualified_firm,
        qualified_domain,
        "contact@refresh-qualified.example",
    )
    qualified_url = CrawlUrl(
        domain_id=qualified_domain.id,
        url="https://refresh-qualified.example/contact",
        depth=1,
        status="completed",
    )

    _unqualified_firm, unqualified_domain = _site(db_session, "refresh-unqualified")
    unqualified_url = CrawlUrl(
        domain_id=unqualified_domain.id,
        url="https://refresh-unqualified.example/contact",
        depth=1,
        status="completed",
    )
    db_session.add_all([qualified_url, unqualified_url])
    db_session.commit()

    enqueued = []
    monkeypatch.setattr(
        "app.worker.enqueue",
        lambda _db, key, job_type, **kwargs: enqueued.append((key, job_type, kwargs)),
    )

    result = refresh_verified_domain_crawls(db_session)

    assert result["domains_checked"] == 2
    assert result["already_qualified"] == 1
    assert result["crawl_jobs_queued"] == 1
    assert db_session.get(CrawlUrl, qualified_url.id).status == "completed"
    assert db_session.get(CrawlUrl, unqualified_url.id).status == "queued"
    assert len(enqueued) == 1
    assert enqueued[0][2]["domain_id"] == unqualified_domain.id
