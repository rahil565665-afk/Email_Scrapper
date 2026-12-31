import csv
from pathlib import Path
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

def test_ambiguous_osm_firm_matches_both_require_manual_review():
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
