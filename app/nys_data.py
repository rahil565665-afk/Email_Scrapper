"""Constants and pure transformations for the official NY attorney and OSM sources.

The NYS Attorney Registrations dataset contains attorney/company office records, not
websites or email addresses. Websites are discovered separately from public OSM data.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from app.normalize import normalize_address, normalize_name, normalize_phone, normalize_state, normalize_zip

NYS_SOURCE_NAME = "nys_attorney_registrations"
NYS_DATASET_ID = "eqw2-r5nb"
NYS_DATASET_LANDING_URL = "https://data.ny.gov/d/eqw2-r5nb"
NYS_SODA_URL = "https://data.ny.gov/resource/eqw2-r5nb.csv"
NYS_OSM_PBF_URL = "https://download.geofabrik.de/north-america/us/new-york-latest.osm.pbf"
NYS_OSM_ATTRIBUTION_URL = "https://www.openstreetmap.org/copyright"
NYS_GEOFABRIK_PAGE = "https://download.geofabrik.de/north-america/us/new-york.html"

NYS_REQUIRED_IMPORT_COLUMNS = frozenset(
    {"registration_number", "first_name", "last_name", "company_name", "city", "state"}
)


def normalized_column_name(value: object) -> str:
    """Normalize CSV labels such as 'Company Name' and 'company_name' identically."""
    return re.sub(r"[^a-z0-9]+", "_", str(value).strip().lstrip("\ufeff").casefold()).strip("_")


def is_nys_registration_header(columns: list[str] | tuple[str, ...]) -> bool:
    """Detect the official NYS attorney registration CSV from its stable API fields."""
    normalized = {normalized_column_name(column) for column in columns}
    return NYS_REQUIRED_IMPORT_COLUMNS.issubset(normalized)


def canonicalize_nys_record(raw: dict[str, Any]) -> dict[str, Any]:
    """Map the official 20-column NYS attorney export into the app's firm schema."""
    source = {normalized_column_name(key): value for key, value in raw.items()}

    def value(*keys: str) -> str | None:
        for key in keys:
            item = source.get(key)
            if item is not None and str(item).strip():
                return str(item).strip()
        return None

    company = value("company_name")
    first = value("first_name")
    middle = value("middle_name")
    last = value("last_name")
    suffix = value("suffix")
    attorney_name = " ".join(part for part in (first, middle, last, suffix) if part)

    street = " ".join(
        part for part in (value("street_1"), value("street_2")) if part
    ) or None

    # Preserve the complete source row while adding canonical fields consumed by
    # the existing importer. The registration number remains attached to the
    # attorney, but is intentionally NOT used as the firm identity.
    result = dict(raw)
    result.update(
        {
            "firm_name": company,
            "attorney_name": attorney_name or None,
            "bar_number": value("registration_number"),
            "street_address": street,
            "city": value("city"),
            "state": normalize_state(value("state")),
            "zip_code": normalize_zip(value("zip")),
            "phone_number": value("phone_number"),
            "country": value("country"),
            "county": value("county"),
            "attorney_status": value("status"),
            "year_admitted": value("year_admitted"),
            "source_url": NYS_DATASET_LANDING_URL,
        }
    )
    return result


def is_nys_office_record(record: dict[str, Any]) -> bool:
    """Keep named company/office records whose registered office is in New York."""
    canonical = canonicalize_nys_record(record)
    return bool(canonical.get("firm_name")) and canonical.get("state") == "NY"


def build_nys_firm_identity_key(record: dict[str, Any]) -> str | None:
    """Stable office-level identity shared by attorneys at the same named office.

    The attorney registration number is deliberately excluded. Different office
    addresses remain separate firm-location records. Where street is absent,
    phone/ZIP/city provide progressively weaker but stable grouping.
    """
    row = canonicalize_nys_record(record)
    name = normalize_name(row.get("firm_name"))
    if not name or row.get("state") != "NY":
        return None

    city = normalize_name(row.get("city"))
    state = row.get("state") or ""
    address = normalize_address(row.get("street_address"))
    phone = normalize_phone(row.get("phone_number"))
    zip_code = normalize_zip(row.get("zip_code"))

    if address:
        location = f"address:{address}"
    elif phone:
        location = f"phone:{phone}"
    elif zip_code:
        location = f"zip:{zip_code}"
    elif city:
        location = f"city:{city}"
    else:
        # Without any location evidence, do not merge different attorneys merely
        # because they share an employer string.
        registration = str(row.get("bar_number") or "unknown").strip()
        location = f"registration:{registration}"

    identity = "|".join((name, location, f"city:{city}", f"state:{state}"))
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"nys:{digest}"


def extract_osm_law_office(tags: dict[str, str], element_type: str, element_id: int) -> dict[str, Any] | None:
    """Return a normalized OSM lawyer-office record; ignore non-law offices."""
    if str(tags.get("office", "")).casefold() != "lawyer":
        return None
    name = str(tags.get("name") or "").strip()
    if not name:
        return None

    street_parts = (
        tags.get("addr:housenumber"),
        tags.get("addr:street"),
        tags.get("addr:unit"),
    )
    address = " ".join(str(part).strip() for part in street_parts if part and str(part).strip())
    city = tags.get("addr:city") or tags.get("is_in:city") or tags.get("addr:place")
    website = tags.get("contact:website") or tags.get("website") or tags.get("url")
    email = tags.get("contact:email") or tags.get("email")
    phone = tags.get("contact:phone") or tags.get("phone")
    postcode = tags.get("addr:postcode")

    return {
        "name": name,
        "city": str(city).strip() if city else None,
        "state": normalize_state(tags.get("addr:state") or "NY"),
        "address": address or None,
        "zip_code": str(postcode).strip() if postcode else None,
        "phone": str(phone).strip() if phone else None,
        "website": str(website).strip() if website else None,
        "email": str(email).strip().casefold() if email else None,
        "osm_element_type": element_type,
        "osm_element_id": int(element_id),
        "osm_url": f"https://www.openstreetmap.org/{element_type}/{element_id}",
    }
