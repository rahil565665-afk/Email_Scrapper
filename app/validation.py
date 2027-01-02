from dataclasses import dataclass
from threading import Lock
from time import monotonic

import dns.exception
import dns.resolver
from email_validator import EmailNotValidError, validate_email


@dataclass(frozen=True)
class EmailValidation:
    syntax_status: str
    dns_status: str
    mx_status: str


_DOMAIN_CACHE: dict[str, tuple[float, EmailValidation]] = {}
_DOMAIN_CACHE_LOCK = Lock()
_DOMAIN_CACHE_SECONDS = 6 * 60 * 60
_DNS_FAILURE_CACHE_SECONDS = 60


def _resolve_domain_mail_route(domain: str, timeout: float) -> EmailValidation:
    """Resolve MX once per domain and cache stable DNS results."""
    key = domain.casefold().rstrip(".")
    now = monotonic()
    with _DOMAIN_CACHE_LOCK:
        cached = _DOMAIN_CACHE.get(key)
        if cached and cached[0] > now:
            return cached[1]
        if cached:
            _DOMAIN_CACHE.pop(key, None)

    resolver = dns.resolver.Resolver()
    resolver.lifetime = timeout
    resolver.timeout = timeout
    try:
        answers = list(resolver.resolve(key, "MX"))
        exchanges = [str(record.exchange).rstrip(".") for record in answers]
        # A valid Null MX is a single MX record with preference 0 and the
        # root exchange ("."). A root record alongside a real MX must not
        # cause a domain with a working mail route to be rejected.
        if any(exchanges):
            result = EmailValidation("valid", "resolved", "mx_found")
        elif len(answers) == 1 and int(getattr(answers[0], "preference", 0)) == 0:
            result = EmailValidation("valid", "resolved", "null_mx")
        else:
            # An empty or malformed MX RRset is inconclusive, not proof of
            # a deliverable mail route.
            return EmailValidation("valid", "unknown", "unknown")
    except dns.resolver.NoAnswer:
        # SMTP may use implicit MX via A/AAAA only if no explicit MX exists.
        try:
            for record_type in ("A", "AAAA"):
                try:
                    resolver.resolve(key, record_type)
                    break
                except dns.resolver.NoAnswer:
                    continue
            result = EmailValidation("valid", "resolved", "no_mx")
        except dns.resolver.NXDOMAIN:
            result = EmailValidation("valid", "dns_failure", "dns_failure")
        except dns.exception.Timeout:
            return EmailValidation("valid", "unknown", "unknown")
        except dns.exception.DNSException:
            return EmailValidation("valid", "unknown", "unknown")
    except dns.resolver.NXDOMAIN:
        result = EmailValidation("valid", "dns_failure", "dns_failure")
    except dns.exception.Timeout:
        return EmailValidation("valid", "unknown", "unknown")
    except dns.exception.DNSException:
        return EmailValidation("valid", "unknown", "unknown")

    ttl = _DOMAIN_CACHE_SECONDS if result.dns_status == "resolved" else _DNS_FAILURE_CACHE_SECONDS
    with _DOMAIN_CACHE_LOCK:
        _DOMAIN_CACHE[key] = (monotonic() + ttl, result)
    return result


def validate_business_email(address: str, timeout: float = 2.0) -> EmailValidation:
    try:
        validate_email(address, check_deliverability=False)
    except EmailNotValidError:
        return EmailValidation("invalid_syntax", "not_checked", "not_checked")
    _local, domain = address.rsplit("@", 1)
    return _resolve_domain_mail_route(domain, timeout)


def clear_validation_cache() -> None:
    """Clear DNS cache; intended for tests and diagnostics."""
    with _DOMAIN_CACHE_LOCK:
        _DOMAIN_CACHE.clear()
