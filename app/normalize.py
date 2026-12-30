import re
import unicodedata
from urllib.parse import urlparse, urlunparse

try:
    import tldextract
except ImportError:  # pragma: no cover - production installs the pinned dependency
    tldextract = None

# Disable runtime downloads: tldextract ships a bundled suffix snapshot. The fallback
# exists only for constrained test environments; production installs tldextract.
_EXTRACTOR = tldextract.TLDExtract(suffix_list_urls=()) if tldextract else None
_MULTI_LABEL_SUFFIXES = {
    "co.uk", "org.uk", "gov.uk", "ac.uk", "com.au", "net.au", "org.au",
    "co.nz", "org.nz", "co.in", "firm.in", "net.in", "org.in", "com.br",
    "com.mx", "co.jp", "co.za", "com.sg", "com.hk",
}
_STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY",
}


def _text(value: object | None) -> str | None:
    if value is None:
        return None
    result = str(value).strip()
    return result or None


def normalize_name(value: object | None) -> str:
    raw = _text(value) or ""
    raw = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    raw = raw.casefold().replace("&", " and ")
    raw = re.sub(r"\bp\.c\.", " ", raw)
    raw = re.sub(r"\b(llp|llc|pllc|pc|incorporated|inc|professional corporation)\b", " ", raw)
    return re.sub(r"[^a-z0-9]+", " ", raw).strip()


def normalize_address(value: object | None) -> str | None:
    raw = _text(value)
    if not raw:
        return None
    raw = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    raw = raw.casefold()
    raw = re.sub(r"\b(street|st\.)\b", "st", raw)
    raw = re.sub(r"\b(avenue|ave\.)\b", "ave", raw)
    raw = re.sub(r"\b(road|rd\.)\b", "rd", raw)
    raw = re.sub(r"\b(suite|ste\.)\b", "ste", raw)
    return re.sub(r"[^a-z0-9]+", " ", raw).strip() or None


def normalize_phone(value: object | None) -> str | None:
    raw = _text(value)
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) >= 7 else None


def normalize_zip(value: object | None) -> str | None:
    raw = _text(value)
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    return digits[:5] if len(digits) >= 5 else (digits or None)


def normalize_state(value: object | None) -> str | None:
    raw = _text(value)
    if not raw:
        return None
    normalized = raw.casefold().replace(".", "").strip()
    if len(normalized) == 2:
        return normalized.upper()
    return _STATE_NAMES.get(normalized, raw.upper() if len(raw) == 2 else raw.title())


def normalize_url(value: object | None) -> str | None:
    raw = _text(value)
    if not raw:
        return None
    try:
        initial = urlparse(raw)
        if initial.scheme and initial.scheme.lower() not in {"http", "https"}:
            return None
        if not initial.scheme:
            raw = "https://" + raw
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return None
        host = parsed.hostname.encode("idna").decode("ascii").lower().rstrip(".")
    except (ValueError, UnicodeError):
        return None
    if not host or " " in host:
        return None
    netloc = host
    try:
        port = parsed.port
    except ValueError:
        return None
    if port and port not in {80, 443}:
        netloc = f"{host}:{port}"
    path = parsed.path or "/"
    return urlunparse((parsed.scheme.lower(), netloc, path, "", parsed.query, ""))


def registrable_domain(value: str) -> str:
    host = urlparse(value if "://" in value else f"https://{value}").hostname or value
    host = host.lower().rstrip(".")
    if _EXTRACTOR is not None:
        extracted = _EXTRACTOR(host)
        return extracted.top_domain_under_public_suffix or host
    labels = host.split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in _MULTI_LABEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def host_from_url(value: str) -> str:
    return (urlparse(value if "://" in value else f"https://{value}").hostname or "").lower()


def build_identity_key(record: dict, row_number: int, import_id: int) -> str:
    state = normalize_state(record.get("state")) or ""
    bar = _text(record.get("bar_number"))
    name = normalize_name(record.get("firm_name") or record.get("name"))
    if bar:
        # Bar numbers identify attorneys more often than firms. Pair the number with
        # firm identity so a shared attorney never merges two unrelated firms.
        return f"bar:{state}:{re.sub(r'[^a-zA-Z0-9]', '', bar).casefold()}|firm:{name}"

    address = normalize_address(record.get("street_address") or record.get("address"))
    phone = normalize_phone(record.get("phone_number") or record.get("phone"))
    zip_code = normalize_zip(record.get("zip_code") or record.get("zip"))
    city = normalize_name(record.get("city"))
    location = f"city:{city}|state:{state}"
    if address:
        suffix = f"address:{address}|{location}"
    elif phone:
        suffix = f"phone:{phone}|{location}"
    elif zip_code:
        suffix = f"location:{city}:{state}:{zip_code}"
    else:
        # A name alone is not sufficiently unique; preserve separate records until
        # stronger identifying information becomes available.
        suffix = f"source:{import_id}:{row_number}"
    return f"name:{name}|{suffix}"
