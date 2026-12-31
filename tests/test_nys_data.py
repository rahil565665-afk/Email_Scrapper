from app.nys_data import (
    NYS_DATASET_LANDING_URL,
    build_nys_firm_identity_key,
    canonicalize_nys_record,
    extract_osm_law_office,
    is_nys_office_record,
)


def sample_row(**overrides):
    row = {
        "registration_number": "1234567",
        "first_name": "ALEX",
        "middle_name": "Q",
        "last_name": "SMITH",
        "suffix": "",
        "company_name": "SMITH & JONES LLP",
        "street_1": "100 MAIN STREET",
        "street_2": "SUITE 400",
        "city": "NEW YORK",
        "state": "NY",
        "zip": "10001",
        "phone_number": "(212) 555-0100",
        "country": "UNITED STATES OF AMERICA",
        "county": "New York",
        "status": "Currently registered",
    }
    row.update(overrides)
    return row


def test_nys_record_maps_company_and_attorney_fields():
    result = canonicalize_nys_record(sample_row())
    assert result["firm_name"] == "SMITH & JONES LLP"
    assert result["attorney_name"] == "ALEX Q SMITH"
    assert result["bar_number"] == "1234567"
    assert result["street_address"] == "100 MAIN STREET SUITE 400"
    assert result["zip_code"] == "10001"
    assert result["state"] == "NY"
    assert result["source_url"] == NYS_DATASET_LANDING_URL


def test_same_office_groups_attorneys_without_using_bar_number():
    first = sample_row(registration_number="1111111", first_name="ALEX")
    second = sample_row(registration_number="2222222", first_name="JAMIE", last_name="JONES")
    assert build_nys_firm_identity_key(first) == build_nys_firm_identity_key(second)


def test_different_office_locations_remain_separate_firms():
    first = sample_row()
    second = sample_row(street_1="900 BROADWAY", street_2="FLOOR 2")
    assert build_nys_firm_identity_key(first) != build_nys_firm_identity_key(second)


def test_nys_import_keeps_only_named_new_york_offices():
    assert is_nys_office_record(sample_row())
    assert not is_nys_office_record(sample_row(state="NJ"))
    assert not is_nys_office_record(sample_row(company_name=""))


def test_osm_parser_extracts_law_office_website_contact_and_provenance():
    record = extract_osm_law_office(
        {
            "office": "lawyer",
            "name": "Smith & Jones LLP",
            "website": "https://smithjones.example",
            "contact:email": "info@smithjones.example",
            "addr:city": "New York",
            "addr:state": "NY",
            "addr:housenumber": "100",
            "addr:street": "Main Street",
            "addr:unit": "Suite 400",
            "contact:phone": "212-555-0100",
        },
        "way",
        987654,
    )
    assert record is not None
    assert record["website"] == "https://smithjones.example"
    assert record["email"] == "info@smithjones.example"
    assert record["city"] == "New York"
    assert record["address"] == "100 Main Street Suite 400"
    assert record["osm_url"] == "https://www.openstreetmap.org/way/987654"


def test_osm_parser_rejects_non_lawyer_businesses():
    assert extract_osm_law_office(
        {"office": "estate_agent", "name": "Smith Realty", "website": "https://example.com"},
        "node",
        123,
    ) is None

    
def test_detects_official_nys_registration_csv_header():
    header = [
        "Registration Number",
        "First Name",
        "Middle Name",
        "Last Name",
        "Suffix",
        "Company Name",
        "Street 1",
        "Street 2",
        "City",
        "State",
    ]
    from app.nys_data import is_nys_registration_header

    assert is_nys_registration_header(header)
    assert not is_nys_registration_header(["firm_name", "city", "state", "website"])
