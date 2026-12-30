from dataclasses import dataclass

import dns.exception
import dns.resolver
from email_validator import EmailNotValidError, validate_email


@dataclass(frozen=True)
class EmailValidation:
    syntax_status: str
    dns_status: str
    mx_status: str


def validate_business_email(address: str, timeout: float = 3.0) -> EmailValidation:
    try:
        validated = validate_email(address, check_deliverability=False)
        domain = validated.domain
    except EmailNotValidError:
        return EmailValidation("invalid_syntax", "not_checked", "not_checked")

    resolver = dns.resolver.Resolver()
    resolver.lifetime = timeout
    resolver.timeout = timeout
    try:
        answers = resolver.resolve(domain, "MX")
        exchanges = [str(record.exchange).rstrip(".") for record in answers]
        if exchanges == [""] or "" in exchanges:
            return EmailValidation("valid", "resolved", "null_mx")
        return EmailValidation("valid", "resolved", "mx_found")
    except dns.resolver.NoAnswer:
        # RFC 7505: a Null MX is a single MX record with preference 0 and exchange '.'
        try:
            a_records = resolver.resolve(domain, "A")
            return EmailValidation("valid", "resolved", "no_mx") if a_records else EmailValidation(
                "valid", "resolved", "no_mx"
            )
        except (dns.exception.DNSException, OSError):
            return EmailValidation("valid", "dns_failure", "no_mx")
    except dns.resolver.NXDOMAIN:
        return EmailValidation("valid", "dns_failure", "dns_failure")
    except dns.exception.Timeout:
        return EmailValidation("valid", "unknown", "unknown")
    except dns.exception.DNSException:
        return EmailValidation("valid", "unknown", "unknown")
