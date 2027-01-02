import csv

from urllib.parse import parse_qs

import httpx

from app import nys_source


def test_nys_csv_downloader_paginates_and_removes_duplicate_headers(monkeypatch, tmp_path):
    monkeypatch.setattr(nys_source, "PAGE_SIZE", 2)

    pages = {
        0: (
            "registration_number,first_name,middle_name,last_name,suffix,company_name,street_1,street_2,"
            "city,state,zip,zip_plus_four,country,county,phone_number,year_admitted,"
            "judicial_department_of_admission,law_school,status,next_registration\n"
            "1000001,ALEX,,SMITH,,SMITH LLP,100 MAIN ST,,NEW YORK,NY,10001,,USA,New York,2125550100,2001,1,LAW SCHOOL,Currently registered,Jan 2027\n"
            "1000002,JAMIE,,JONES,,SMITH LLP,100 MAIN ST,,NEW YORK,NY,10001,,USA,New York,2125550100,2002,1,LAW SCHOOL,Currently registered,Jan 2027\n"
        ),
        2: (
            "registration_number,first_name,middle_name,last_name,suffix,company_name,street_1,street_2,"
            "city,state,zip,zip_plus_four,country,county,phone_number,year_admitted,"
            "judicial_department_of_admission,law_school,status,next_registration\n"
            "1000003,TAYLOR,,BROWN,,BROWN LLP,20 BROADWAY,,NEW YORK,NY,10002,,USA,New York,2125550200,2003,1,LAW SCHOOL,Currently registered,Jan 2027\n"
        ),
    }

    def handler(request):
        query = request.url.query.decode() if isinstance(request.url.query, bytes) else request.url.query
        offset = int(parse_qs(query).get("$offset", ["0"])[0])
        return httpx.Response(200, text=pages[offset], request=request)

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client

    def client_factory(**kwargs):
        return real_client(transport=transport, **kwargs)

    monkeypatch.setattr(nys_source.httpx, "Client", client_factory)
    destination = tmp_path / "nys.csv"

    result = nys_source.download_nys_registration_csv(destination)

    assert result == {"rows": 3, "pages": 2}
    with destination.open(encoding="utf-8", newline="") as source:
        rows = list(csv.DictReader(source))
    assert len(rows) == 3
    assert [row["registration_number"] for row in rows] == ["1000001", "1000002", "1000003"]

def test_osm_pbf_download_resumes_after_interrupted_connection(monkeypatch, tmp_path):
    monkeypatch.setattr(nys_source, "MIN_OSM_BYTES", 1)
    monkeypatch.setattr(nys_source, "MAX_OSM_BYTES", 100)
    monkeypatch.setattr(nys_source, "OSM_DOWNLOAD_MAX_ATTEMPTS", 2)
    monkeypatch.setattr(nys_source.time, "sleep", lambda _seconds: None)

    requests = []

    class InterruptedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"abcde"
            raise httpx.RemoteProtocolError("simulated connection drop")

        def close(self):
            pass

    def handler(request):
        requests.append(request)
        range_header = request.headers.get("Range")
        if range_header is None:
            return httpx.Response(
                200,
                headers={"Content-Length": "10"},
                stream=InterruptedStream(),
                request=request,
            )
        assert range_header == "bytes=5-"
        return httpx.Response(
            206,
            headers={"Content-Length": "5", "Content-Range": "bytes 5-9/10"},
            stream=httpx.ByteStream(b"fghij"),
            request=request,
        )

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client

    def client_factory(**kwargs):
        return real_client(transport=transport, **kwargs)

    monkeypatch.setattr(nys_source.httpx, "Client", client_factory)
    destination = tmp_path / "new-york.osm.pbf"

    result = nys_source.download_nys_osm_pbf(destination)

    assert result == destination
    assert destination.read_bytes() == b"abcdefghij"
    assert len(requests) == 2
    assert requests[1].headers["Range"] == "bytes=5-"

def test_ambiguous_osm_firm_matches_are_not_auto_accepted():
    firms = [
        {
            "id": firm_id,
            "name": "Smith Law Group LLP",
            "normalized_name": "smith law group",
            "city": "New York",
            "state": "NY",
            "address": "100 Main Street",
            "phone": "2125550100",
        }
        for firm_id in (1, 2)
    ]
    office = {
        "name": "Smith Law Group LLP",
        "city": "New York",
        "state": "NY",
        "address": "100 Main Street",
        "phone": "2125550100",
        "website": "https://smithlaw.example",
    }

    ranked = nys_source._rank_firm_matches(
        office,
        {"smith law group": firms},
        {"new york": firms},
    )

    assert len(ranked) == 2
    assert ranked[0]["score"]["score"] == ranked[1]["score"]["score"]
    assert all(not item["score"]["auto_accept"] for item in ranked)


def test_unique_exact_name_and_city_match_is_auto_accepted():
    firms = [
        {
            "id": 1,
            "name": "Smith Law Group LLP",
            "normalized_name": "smith law group",
            "city": "New York",
            "state": "NY",
            "address": None,
            "phone": None,
            "zip_code": None,
        },
        {
            "id": 2,
            "name": "Smith Law Group LLP",
            "normalized_name": "smith law group",
            "city": "Buffalo",
            "state": "NY",
            "address": None,
            "phone": None,
            "zip_code": None,
        },
    ]
    office = {
        "name": "Smith Law Group LLP",
        "city": "New York",
        "state": "NY",
        "website": "https://smithlawgroup.com",
    }

    ranked = nys_source._rank_firm_matches(
        office,
        {"smith law group": firms},
        {"new york": [firms[0]], "buffalo": [firms[1]]},
    )

    assert len(ranked) == 1
    assert ranked[0]["firm"]["id"] == 1
    assert ranked[0]["score"]["auto_accept"] is True


def test_social_and_legal_directory_sites_are_not_auto_crawled():
    firms = [
        {
            "id": 1,
            "name": "Smith Law Group LLP",
            "normalized_name": "smith law group",
            "city": "New York",
            "state": "NY",
            "address": None,
            "phone": None,
            "zip_code": None,
        }
    ]
    for website in ("https://www.linkedin.com/company/smith-law", "https://www.avvo.com/attorneys/smith"):
        office = {"name": "Smith Law Group LLP", "city": "New York", "website": website}
        assert nys_source._rank_firm_matches(office, {"smith law group": firms}, {"new york": firms}) == []


def test_low_confidence_osm_match_is_saved_as_auto_skipped(db_session):
    from app.models import Domain, DomainCandidate, Firm

    firm = Firm(
        name="Smith Law Group LLP",
        normalized_name="smith law group",
        identity_key="test:smith-law-group",
        city="New York",
        state="NY",
    )
    db_session.add(firm)
    db_session.flush()

    match = {
        "firm": {"id": firm.id},
        "score": {
            "url": "https://unrelated-example.com",
            "score": 55,
            "auto_accept": False,
            "auto_skip_reason": "insufficient_identity_evidence",
            "evidence": {"name_similarity_percent": 100, "city_match": False},
        },
    }
    office = {"osm_url": "https://www.openstreetmap.org/node/1", "osm_element_type": "node", "osm_element_id": 1}

    result = nys_source._save_osm_match(db_session, office, match)

    candidate = db_session.query(DomainCandidate).one()
    assert result == "auto_skipped_low_confidence"
    assert candidate.review_status == "auto_skipped"
    assert candidate.evidence["automatic_decision_reason"] == "insufficient_identity_evidence"
    assert db_session.query(Domain).count() == 0


def test_legacy_unique_exact_name_city_candidate_is_automatically_crawled(db_session):
    from app.models import CrawlJob, Domain, DomainCandidate, Firm

    firm = Firm(
        name="Smith Law Group LLP",
        normalized_name="smith law group",
        identity_key="test:smith-legacy",
        city="New York",
        state="NY",
    )
    db_session.add(firm)
    db_session.flush()
    candidate = DomainCandidate(
        firm_id=firm.id,
        candidate_url="https://smithlawgroup.com",
        source="openstreetmap_geofabrik_ny",
        confidence_score=55,
        evidence={
            "name_similarity": 40,
            "city_match": True,
            "osm_element_id": 123,
            "osm_element_type": "node",
        },
        review_status="pending",
    )
    db_session.add(candidate)
    db_session.commit()

    result = nys_source.auto_resolve_legacy_pending_candidates(db_session)

    domain = db_session.query(Domain).one()
    crawl_job = db_session.query(CrawlJob).filter_by(job_type="crawl", domain_id=domain.id).one()
    assert result == {"accepted": 1, "reused": 0, "auto_skipped": 0}
    assert candidate.review_status == "accepted"
    assert crawl_job.status == "queued"


def test_legacy_ambiguous_candidate_is_auto_skipped_without_crawl(db_session):
    from app.models import CrawlJob, Domain, DomainCandidate, Firm

    firms = [
        Firm(
            name="Smith Law Group LLP",
            normalized_name="smith law group",
            identity_key=f"test:smith-duplicate-{index}",
            city="New York",
            state="NY",
            address=f"{index} Main Street",
        )
        for index in (1, 2)
    ]
    db_session.add_all(firms)
    db_session.flush()
    candidate = DomainCandidate(
        firm_id=firms[0].id,
        candidate_url="https://smithlawgroup.com",
        source="openstreetmap_geofabrik_ny",
        confidence_score=55,
        evidence={
            "name_similarity": 40,
            "city_match": True,
            "osm_element_id": 123,
            "osm_element_type": "node",
        },
        review_status="pending",
    )
    db_session.add(candidate)
    db_session.commit()

    result = nys_source.auto_resolve_legacy_pending_candidates(db_session)

    assert result == {"accepted": 0, "reused": 0, "auto_skipped": 1}
    assert candidate.review_status == "auto_skipped"
    assert db_session.query(Domain).count() == 0
    assert db_session.query(CrawlJob).filter_by(job_type="crawl").count() == 0


def test_high_confidence_osm_match_automatically_queues_crawl(db_session):
    from app.models import CrawlJob, Domain, Firm

    firm = Firm(
        name="Example Legal Group",
        normalized_name="example legal group",
        identity_key="test:example-legal-group-auto",
        city="New York",
        state="NY",
    )
    db_session.add(firm)
    db_session.flush()
    match = {
        "firm": {"id": firm.id},
        "score": {
            "url": "https://examplelegalgroup.com",
            "score": 55,
            "auto_accept": True,
            "evidence": {"name_similarity_percent": 100, "city_match": True},
        },
    }
    office = {"osm_url": "https://www.openstreetmap.org/node/2", "osm_element_type": "node", "osm_element_id": 2}

    result = nys_source._save_osm_match(db_session, office, match)

    domain = db_session.query(Domain).one()
    crawl = db_session.query(CrawlJob).filter_by(job_type="crawl", domain_id=domain.id).one()
    assert result == "accepted"
    assert domain.verification_status == "verified"
    assert crawl.status == "queued"


def test_existing_domain_is_reused_and_crawl_job_is_not_duplicated(db_session):
    from app.models import CrawlJob, Domain, Firm

    firm = Firm(
        name="Example Legal Group",
        normalized_name="example legal group",
        identity_key="test:example-legal-group-existing",
        city="New York",
        state="NY",
    )
    db_session.add(firm)
    db_session.flush()
    domain = Domain(
        firm_id=firm.id,
        domain="examplelegalgroup.com",
        registrable_domain="examplelegalgroup.com",
        website_url="https://examplelegalgroup.com",
        discovery_source="openstreetmap_geofabrik_ny",
        verification_status="verified",
    )
    db_session.add(domain)
    db_session.commit()
    match = {
        "firm": {"id": firm.id},
        "score": {
            "url": "https://examplelegalgroup.com/contact",
            "score": 55,
            "auto_accept": True,
            "evidence": {"name_similarity_percent": 100, "city_match": True},
        },
    }
    office = {"osm_url": "https://www.openstreetmap.org/node/3", "osm_element_type": "node", "osm_element_id": 3}

    first = nys_source._save_osm_match(db_session, office, match)
    second = nys_source._save_osm_match(db_session, office, match)
    db_session.commit()

    assert first == second == "existing"
    assert db_session.query(Domain).filter_by(firm_id=firm.id).count() == 1
    assert db_session.query(CrawlJob).filter_by(job_type="crawl", domain_id=domain.id).count() == 1



def test_candidate_site_identity_requires_content_and_location():
    from app.models import DomainCandidate, Firm

    firm = Firm(
        name="Sullivan & Cromwell LLP",
        normalized_name="sullivan and cromwell",
        identity_key="test:sullivan-cromwell",
        city="New York",
        state="NY",
        zip_code="10004",
    )
    candidate = DomainCandidate(
        firm_id=1,
        candidate_url="https://www.sullcrom.com/",
        source="openstreetmap_geofabrik_ny",
        confidence_score=75,
        evidence={"city_match": True, "zip_match": True},
        review_status="auto_skipped",
    )
    good_site = {
        "title": "Sullivan & Cromwell | Global Law Firm",
        "headings": ["Sullivan & Cromwell"],
        "text": "New York NY 10004 Contact our attorneys.",
        "pages": 2,
    }
    assert nys_source._candidate_site_identity(firm, candidate, good_site)["accepted"] is True

    unrelated = {
        "title": "Example Real Estate Company",
        "headings": ["Welcome"],
        "text": "New York NY 10004",
        "pages": 2,
    }
    assert nys_source._candidate_site_identity(firm, candidate, unrelated)["accepted"] is False


def test_candidate_site_identity_accepts_matching_domain_and_page_location():
    from app.models import DomainCandidate, Firm

    firm = Firm(
        name="THE LAW OFFICES OF MICHAEL J HERBERGER PLLC",
        normalized_name="the law offices of michael j herberger",
        identity_key="test:herberger-site",
        city="BUFFALO",
        state="NY",
        address="474 ELMWOOD AVE STE 202",
        phone="(716) 870-0565",
        zip_code="14222",
    )
    candidate = DomainCandidate(
        firm_id=1,
        candidate_url="https://www.michaeljherbergeresq.com/",
        source="openstreetmap_geofabrik_ny",
        confidence_score=60.13,
        evidence={"city_match": True, "phone_match": True, "address_score": 20.0},
        review_status="auto_skipped",
    )
    site = {
        "title": "Buffalo NY Eviction Law",
        "headings": ["Eviction Law"],
        "text": "Buffalo NY 14222 716-870-0565 474 Elmwood Ave Ste 202",
        "pages": 2,
    }

    result = nys_source._candidate_site_identity(firm, candidate, site)

    assert result["accepted"] is True
    assert result["domain_name_match"] is True


def test_candidate_site_identity_accepts_exact_brand_with_osm_location_evidence():
    from app.models import DomainCandidate, Firm

    firm = Firm(
        name="BRUCE D. KATZ & ASSOCIATES",
        normalized_name="bruce d katz and associates",
        identity_key="test:bruce-katz-site",
        city="NEW YORK",
        state="NY",
        address="225 BROADWAY FL 37",
        phone="(212) 233-3434",
    )
    candidate = DomainCandidate(
        firm_id=1,
        candidate_url="https://brucedkatzlaw.com/",
        source="openstreetmap_geofabrik_ny",
        confidence_score=58.47,
        evidence={"city_match": True, "phone_match": True, "address_score": 17.56},
        review_status="auto_skipped",
    )
    site = {
        "title": "Bruce D. Katz and Associates",
        "headings": ["Bruce D. Katz and Associates"],
        "text": "Bruce D. Katz and Associates provides legal services.",
        "pages": 1,
    }

    result = nys_source._candidate_site_identity(firm, candidate, site)

    assert result["accepted"] is True
    assert result["body_phrase_match"] is True


def test_candidate_site_identity_does_not_assign_fromen_site_to_mismatched_city():
    from app.models import DomainCandidate, Firm

    firm = Firm(
        name="JOHN J. FROMEN, ATTORNEYS AT LAW PC",
        normalized_name="john j fromen attorneys at law",
        identity_key="test:fromen-snyder-site",
        city="SNYDER",
        state="NY",
        address="4367 HARLEM RD",
        phone="(716) 855-1222",
        zip_code="14226",
    )
    candidate = DomainCandidate(
        firm_id=1,
        candidate_url="https://fromenlaw.com/",
        source="openstreetmap_geofabrik_ny",
        confidence_score=50.77,
        evidence={"city_match": False, "phone_match": True, "address_score": 20.0},
        review_status="auto_skipped",
    )
    site = {
        "title": "Buffalo, New York Personal Injury Lawyers",
        "headings": ["Personal Injury Lawyers"],
        "text": "Buffalo NY 14226 716-855-1222 4367 Harlem Rd",
        "pages": 3,
    }

    result = nys_source._candidate_site_identity(firm, candidate, site)

    assert result["accepted"] is False
    assert result["city_match_on_page"] is False


def test_candidate_site_identity_requires_page_location_for_duplicate_firm_names():
    from app.models import DomainCandidate, Firm

    firm = Firm(
        name="Smith Law Group LLP",
        normalized_name="smith law group",
        identity_key="test:smith-site",
        city="New York",
        state="NY",
    )
    candidate = DomainCandidate(
        firm_id=1,
        candidate_url="https://smithlaw.example/",
        source="openstreetmap_geofabrik_ny",
        confidence_score=80,
        evidence={"city_match": True, "address_score": 20},
        review_status="auto_skipped",
    )
    site = {
        "title": "Smith Law Group | Attorneys",
        "headings": ["Smith Law Group"],
        "text": "New York attorneys and legal services.",
        "pages": 1,
    }
    result = nys_source._candidate_site_identity(firm, candidate, site, duplicate_name_city=True)
    assert result["accepted"] is False
    assert result["reason"] == "duplicate_firm_name_requires_page_level_location_match"


def test_recheck_promotes_content_verified_skipped_candidate(db_session, monkeypatch):
    from app.models import CrawlJob, Domain, DomainCandidate, Firm

    firm = Firm(
        name="Sullivan & Cromwell LLP",
        normalized_name="sullivan and cromwell",
        identity_key="test:sullivan-recheck",
        city="New York",
        state="NY",
        zip_code="10004",
    )
    db_session.add(firm)
    db_session.flush()
    candidate = DomainCandidate(
        firm_id=firm.id,
        candidate_url="https://www.sullcrom.com/",
        source="openstreetmap_geofabrik_ny",
        confidence_score=75,
        evidence={"city_match": True, "zip_match": True, "osm_element_id": 123, "osm_element_type": "node"},
        review_status="auto_skipped",
    )
    db_session.add(candidate)
    db_session.commit()

    monkeypatch.setattr(
        "app.crawler.inspect_candidate_website",
        lambda _url, max_pages=3: {
            "title": "Sullivan & Cromwell | Global Law Firm",
            "headings": ["Sullivan & Cromwell"],
            "text": "New York NY 10004 Contact our attorneys.",
            "pages": 2,
        },
    )
    result = nys_source.recheck_skipped_website_candidates(db_session)

    domain = db_session.query(Domain).one()
    crawl = db_session.query(CrawlJob).filter_by(domain_id=domain.id, job_type="crawl").one()
    assert result["checked"] == 1
    assert result["accepted"] == 1
    assert candidate.review_status == "accepted"
    assert domain.verification_status == "verified"
    assert crawl.status == "queued"



def test_skipped_website_recheck_pages_through_all_candidates(db_session, monkeypatch):
    from app.models import DomainCandidate, Firm

    firms = [
        Firm(
            name=f"Example Legal Group {number}",
            normalized_name=f"example legal group {number}",
            identity_key=f"test:recheck-page-{number}",
            city="New York",
            state="NY",
        )
        for number in (1, 2, 3)
    ]
    db_session.add_all(firms)
    db_session.flush()
    for number, firm in enumerate(firms, start=1):
        db_session.add(
            DomainCandidate(
                firm_id=firm.id,
                candidate_url=f"https://example{number}.com",
                source="openstreetmap_geofabrik_ny",
                confidence_score=50,
                evidence={},
                review_status="auto_skipped",
            )
        )
    db_session.commit()

    inspected = []
    monkeypatch.setattr(
        "app.crawler.inspect_candidate_website",
        lambda url, max_pages=3: inspected.append(url) or {"pages": 0, "blocked": True},
    )

    result = nys_source.recheck_skipped_website_candidates(db_session, batch_size=1)

    assert result["checked"] == 3
    assert result["unreachable"] == 3
    assert len(inspected) == 3


def test_recheck_revisits_old_identity_rejection_after_rule_upgrade(db_session, monkeypatch):
    from app.models import CrawlJob, Domain, DomainCandidate, Firm

    firm = Firm(
        name="THE LAW OFFICES OF MICHAEL J HERBERGER PLLC",
        normalized_name="the law offices of michael j herberger",
        identity_key="test:herberger-identity-upgrade",
        city="BUFFALO",
        state="NY",
        address="474 ELMWOOD AVE STE 202",
        phone="(716) 870-0565",
        zip_code="14222",
    )
    db_session.add(firm)
    db_session.flush()
    candidate = DomainCandidate(
        firm_id=firm.id,
        candidate_url="https://www.michaeljherbergeresq.com/",
        source="openstreetmap_geofabrik_ny",
        confidence_score=60.13,
        evidence={
            "city_match": True,
            "phone_match": True,
            "address_score": 20.0,
            "website_recheck": {
                "completed": True,
                "accepted": False,
                "reason": "website_content_identity_not_confirmed",
                "header_score": 39.34,
            },
        },
        review_status="auto_skipped",
    )
    db_session.add(candidate)
    db_session.commit()

    monkeypatch.setattr(
        "app.crawler.inspect_candidate_website",
        lambda _url, max_pages=3: {
            "title": "Buffalo NY Eviction Law",
            "headings": ["Eviction Law"],
            "text": "Buffalo NY 14222 716-870-0565 474 Elmwood Ave Ste 202",
            "pages": 2,
        },
    )

    result = nys_source.recheck_skipped_website_candidates(db_session)

    domain = db_session.query(Domain).filter_by(firm_id=firm.id).one()
    crawl = db_session.query(CrawlJob).filter_by(domain_id=domain.id, job_type="crawl").one()
    assert result["checked"] == 1
    assert result["accepted"] == 1
    assert candidate.review_status == "accepted"
    assert candidate.evidence["website_recheck"]["identity_check_version"] == 2
    assert crawl.status == "queued"


def test_legacy_completed_timeout_without_attempt_count_is_retried(db_session, monkeypatch):
    from app.models import DomainCandidate, Firm

    firm = Firm(
        name="Legacy Timeout Law Group",
        normalized_name="legacy timeout law group",
        identity_key="test:legacy-timeout-retry",
        city="New York",
        state="NY",
    )
    db_session.add(firm)
    db_session.flush()
    candidate = DomainCandidate(
        firm_id=firm.id,
        candidate_url="https://legacytimeoutlaw.com/",
        source="openstreetmap_geofabrik_ny",
        confidence_score=50,
        evidence={
            "website_recheck": {
                "completed": True,
                "accepted": False,
                "reason": "website_unreachable_or_not_crawlable",
                "error": "CrawlError: Could not retrieve robots.txt: timed out",
            }
        },
        review_status="auto_skipped",
    )
    db_session.add(candidate)
    db_session.commit()

    monkeypatch.setattr(
        "app.crawler.inspect_candidate_website",
        lambda _url, max_pages=3: {
            "pages": 0,
            "error": "temporary network timeout",
            "error_category": "network_error",
            "retryable": True,
        },
    )

    result = nys_source.recheck_skipped_website_candidates(db_session)

    assert result["checked"] == 1
    assert result["retryable"] == 1
    assert candidate.evidence["website_recheck"]["completed"] is False
    assert candidate.evidence["website_recheck"]["attempts"] == 1


def test_later_recheck_can_retry_previously_exhausted_transient_failure(db_session, monkeypatch):
    from app.models import DomainCandidate, Firm

    firm = Firm(
        name="Retry Example Legal Group",
        normalized_name="retry example legal group",
        identity_key="test:recheck-previously-exhausted",
        city="New York",
        state="NY",
    )
    db_session.add(firm)
    db_session.flush()
    candidate = DomainCandidate(
        firm_id=firm.id,
        candidate_url="https://retryexample.com",
        source="openstreetmap_geofabrik_ny",
        confidence_score=50,
        evidence={
            "website_recheck": {
                "completed": True,
                "accepted": False,
                "reason": "transient_failure_retry_exhausted",
                "attempts": 3,
                "error": "temporary network timeout",
            }
        },
        review_status="auto_skipped",
    )
    db_session.add(candidate)
    db_session.commit()

    monkeypatch.setattr(
        "app.crawler.inspect_candidate_website",
        lambda _url, max_pages=3: {
            "pages": 0,
            "error": "temporary network timeout",
            "error_category": "network_error",
            "retryable": True,
        },
    )

    result = nys_source.recheck_skipped_website_candidates(db_session)

    assert result["checked"] == 1
    assert result["retryable"] == 1
    assert candidate.evidence["website_recheck"]["completed"] is False
    assert candidate.evidence["website_recheck"]["attempts"] == 4


def test_transient_skipped_website_failures_are_retried_then_exhausted(db_session, monkeypatch):
    from app.models import DomainCandidate, Firm

    firm = Firm(
        name="Retry Example Legal Group",
        normalized_name="retry example legal group",
        identity_key="test:recheck-transient-retry",
        city="New York",
        state="NY",
    )
    db_session.add(firm)
    db_session.flush()
    candidate = DomainCandidate(
        firm_id=firm.id,
        candidate_url="https://retryexample.com",
        source="openstreetmap_geofabrik_ny",
        confidence_score=50,
        evidence={},
        review_status="auto_skipped",
    )
    db_session.add(candidate)
    db_session.commit()

    monkeypatch.setattr(
        "app.crawler.inspect_candidate_website",
        lambda _url, max_pages=3: {
            "pages": 0,
            "error": "temporary network timeout",
            "error_category": "network_error",
            "retryable": True,
        },
    )

    first = nys_source.recheck_skipped_website_candidates(db_session)
    assert first["retryable"] == 1
    assert candidate.evidence["website_recheck"]["completed"] is False
    assert candidate.evidence["website_recheck"]["attempts"] == 1

    second = nys_source.recheck_skipped_website_candidates(db_session)
    assert second["retryable"] == 1
    assert candidate.evidence["website_recheck"]["attempts"] == 2

    third = nys_source.recheck_skipped_website_candidates(db_session)
    assert third["retryable"] == 0
    assert candidate.evidence["website_recheck"]["completed"] is True
    assert candidate.evidence["website_recheck"]["reason"] == "transient_failure_retry_exhausted"
