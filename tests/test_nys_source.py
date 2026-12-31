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
