import html
import re
from dataclasses import dataclass
from urllib.parse import unquote

from bs4 import BeautifulSoup

EMAIL_RE = re.compile(
    r"(?<![A-Z0-9._%+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![A-Z0-9.-])",
    re.IGNORECASE,
)
OBFUSCATED_RE = re.compile(
    r"(?i)([a-z0-9._%+-]+)\s*(?:\[at\]|\(at\)|\s+at\s+)\s*"
    r"([a-z0-9.-]+)\s*(?:\[dot\]|\(dot\)|\s+dot\s+)\s*([a-z]{2,})"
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
    if "." in local or re.search(r"\d", local):
        return "named_professional"
    return "unclassified"


def _clean_email(raw: str) -> str | None:
    value = unquote(html.unescape(raw)).strip().strip(".,;:<>\"'()[]{}")
    value = value.replace("mailto:", "").split("?", 1)[0].strip().lower()
    if len(value) > 320 or ".." in value or value.count("@") != 1:
        return None
    local, domain = value.rsplit("@", 1)
    if not local or not domain or domain.startswith(".") or domain.endswith("."):
        return None
    if any(char.isspace() for char in value):
        return None
    return value


def extract_emails(document: str, page_url: str = "") -> list[ExtractedEmail]:
    soup = BeautifulSoup(document, "lxml")
    found: dict[str, ExtractedEmail] = {}

    # Parse mailto values separately so query strings and visible labels are retained safely.
    for anchor in soup.select('a[href^="mailto:"]'):
        href = anchor.get("href", "")
        raw = href[7:].split("?", 1)[0]
        email = _clean_email(raw)
        if email:
            found[email] = ExtractedEmail(
                email, raw, "mailto", anchor.get_text(" ", strip=True)[:240], 1.0, classify_email(email)
            )

    # JSON-LD, visible content and footer text are all part of the actual published page.
    for script in soup.select('script[type="application/ld+json"]'):
        script_text = script.get_text(" ", strip=True)
        for match in EMAIL_RE.findall(script_text):
            email = _clean_email(match)
            if email:
                found.setdefault(email, ExtractedEmail(
                    email, match, "json_ld", script_text[:240], 0.98, classify_email(email)
                ))

    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    visible_text = soup.get_text(" ", strip=True)
    page_text = html.unescape(visible_text)
    for match in EMAIL_RE.findall(page_text):
        email = _clean_email(match)
        if not email:
            continue
        start = max(0, page_text.lower().find(match.lower()) - 80)
        snippet = page_text[start:start + 240]
        found.setdefault(email, ExtractedEmail(
            email, match, "visible_text", snippet, 0.95, classify_email(email)
        ))

    for match in OBFUSCATED_RE.finditer(page_text):
        raw = match.group(0)
        reconstructed = _clean_email(f"{match.group(1)}@{match.group(2)}.{match.group(3)}")
        if reconstructed:
            found.setdefault(reconstructed, ExtractedEmail(
                reconstructed, raw, "obfuscated_text", raw[:240], 0.82, classify_email(reconstructed)
            ))

    return list(found.values())
