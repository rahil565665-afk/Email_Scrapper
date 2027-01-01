import html
import re
from dataclasses import dataclass
from urllib.parse import unquote

from bs4 import BeautifulSoup

EMAIL_RE = re.compile(
    r"(?<![A-Z0-9._%+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\\.[A-Z]{2,}(?![A-Z0-9.-])",
    re.IGNORECASE,
)
OBFUSCATED_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+)\\s*(?:\\[at\\]|\\(at\\)|\\s+at\\s+)\\s*"
    r"([a-z0-9.-]+)\\s*(?:\\[dot\\]|\\(dot\\)|\\s+dot\\s+)\\s*([a-z]{2,})"
)


@dataclass(frozen=True)
class ExtractedEmail:
    normalized_email: str
    original_representation: str
    extraction_method: str
    context_snippet: str
    confidence_score: float
    email_category: str


def classify_email(email: str) -> str:
    local = email.split("@", 1)[0].lower()
    if local in {"info", "contact", "office", "mail", "hello", "general"}:
        return "general_business"
    if local in {"intake", "admissions", "legal", "consultation", "newclients", "newclient"}:
        return "client_intake"
    if local in {"billing", "accounts", "careers", "hr", "media", "press"}:
        return "departmental"
    if "." in local or re.search(r"\\d", local):
        return "named_professional"
    return "unclassified"


def _clean_email(raw: str) -> str | None:
    value = unquote(html.unescape(raw)).strip().strip(".,;:<>\\\"'()[]{}")
    value = value.replace("mailto:", "").split("?", 1)[0].strip().lower()
    if len(value) > 320 or ".." in value or value.count("@") != 1:
        return None
    local, domain = value.rsplit("@", 1)
    if not local or not domain or domain.startswith(".") or domain.endswith("."):
        return None
    if any(char.isspace() for char in value):
        return None
    return value


def _decode_cloudflare_email(value: str) -> str | None:
    """Decode Cloudflare's public data-cfemail XOR representation."""
    try:
        encoded = bytes.fromhex(value.strip())
        if len(encoded) < 2:
            return None
        key = encoded[0]
        return bytes(byte ^ key for byte in encoded[1:]).decode("ascii")
    except (ValueError, UnicodeDecodeError):
        return None


def extract_emails(document: str, page_url: str = "") -> list[ExtractedEmail]:
    """Extract published professional email strings from HTML or extracted document text."""
    soup = BeautifulSoup(document, "lxml")
    found: dict[str, ExtractedEmail] = {}

    def add(raw: str, method: str, context: str, confidence: float) -> None:
        email = _clean_email(raw)
        if not email:
            return
        found.setdefault(
            email,
            ExtractedEmail(
                email,
                raw[:500],
                method,
                context[:240],
                confidence,
                classify_email(email),
            ),
        )

    # Parse mailto links, including links containing more than one recipient.
    for anchor in soup.select('a[href^="mailto:"]'):
        href = anchor.get("href", "")
        raw = href[7:].split("?", 1)[0]
        label = anchor.get_text(" ", strip=True)
        matches = EMAIL_RE.findall(unquote(raw))
        if matches:
            for match in matches:
                add(match, "mailto", label or href, 1.0)
        else:
            add(raw, "mailto", label or href, 1.0)

    # Cloudflare Email Address Obfuscation.
    for tag in soup.select("[data-cfemail]"):
        decoded = _decode_cloudflare_email(str(tag.get("data-cfemail") or ""))
        if decoded:
            add(decoded, "cloudflare_obfuscation", tag.get_text(" ", strip=True), 0.98)

    # Contact widgets and accessibility markup may put the email in attributes.
    attribute_names = (
        "data-email", "data-mail", "data-contact-email", "data-recipient",
        "aria-label", "title", "content",
    )
    for tag in soup.find_all(True):
        for attribute in attribute_names:
            value = tag.get(attribute)
            if not value:
                continue
            values = value if isinstance(value, list) else [value]
            for attribute_value in values:
                text_value = html.unescape(str(attribute_value))
                for match in EMAIL_RE.findall(text_value):
                    add(match, "html_attribute", text_value, 0.96)
                for match in OBFUSCATED_RE.finditer(text_value):
                    add(
                        f"{match.group(1)}@{match.group(2)}.{match.group(3)}",
                        "obfuscated_attribute",
                        match.group(0),
                        0.86,
                    )

    # JSON-LD can contain contactPoint.email and organization email values.
    for script in soup.select('script[type="application/ld+json"]'):
        script_text = script.get_text(" ", strip=True)
        for match in EMAIL_RE.findall(script_text):
            add(match, "json_ld", script_text, 0.98)

    # Visible text includes page footers, headers, and contact information.
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    visible_text = soup.get_text(" ", strip=True)
    page_text = html.unescape(visible_text)
    for match in EMAIL_RE.findall(page_text):
        start = max(0, page_text.lower().find(match.lower()) - 80)
        add(match, "visible_text", page_text[start:start + 240], 0.95)
    for match in OBFUSCATED_RE.finditer(page_text):
        add(
            f"{match.group(1)}@{match.group(2)}.{match.group(3)}",
            "obfuscated_text",
            match.group(0),
            0.86,
        )

    # Some CMS widgets keep contact strings in inline configuration attributes.
    decoded_source = html.unescape(document)
    for match in EMAIL_RE.findall(decoded_source):
        add(match, "source_markup", decoded_source[:240], 0.90)
    for match in OBFUSCATED_RE.finditer(decoded_source):
        add(
            f"{match.group(1)}@{match.group(2)}.{match.group(3)}",
            "obfuscated_markup",
            match.group(0),
            0.84,
        )

    return list(found.values())
