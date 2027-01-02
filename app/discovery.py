import logging, re, time
import httpx
from rapidfuzz.fuzz import token_set_ratio
from app.config import settings
from app.normalize import normalize_address, normalize_phone, normalize_url, normalize_zip, registrable_domain

NON_FIRM_WEBSITE_DOMAINS = {
    "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
    "youtube.com", "youtu.be", "yelp.com", "avvo.com", "justia.com",
    "lawyers.com", "lawyer.com", "findlaw.com", "martindale.com", "superlawyers.com",
    "nolo.com", "lawinfo.com",
}


def is_eligible_website_url(value: str | None) -> bool:
    """Reject social profiles and directory listings as firm-owned websites."""
    url = normalize_url(value)
    return bool(url and registrable_domain(url) not in NON_FIRM_WEBSITE_DOMAINS)

log = logging.getLogger(__name__)

def score_domain_candidate(firm: dict, candidate: dict):
    """Score a discovered website using independent business-identity evidence.

    The weighted score is retained for operator diagnostics. Automatic acceptance
    requires strong corroboration; a high name similarity by itself is not enough.
    """
    raw_url = candidate.get("website") or candidate.get("url")
    if not is_eligible_website_url(raw_url):
        return None
    url = normalize_url(raw_url)
    if not url:
        return None

    name = str(firm.get("name") or "")
    other = str(candidate.get("name") or "")
    name_ratio = token_set_ratio(name, other) if name and other else 0
    name_score = name_ratio * 0.40

    city_a = normalize_address(firm.get("city"))
    city_b = normalize_address(candidate.get("city"))
    city_match = bool(city_a and city_b and city_a == city_b)
    state_match = bool(
        firm.get("state")
        and candidate.get("state")
        and str(firm["state"]).casefold() == str(candidate["state"]).casefold()
    )
    location = 15 if city_match and (state_match or not candidate.get("state")) else 0

    address_a = normalize_address(firm.get("address"))
    address_b = normalize_address(candidate.get("address"))
    address_ratio = token_set_ratio(address_a, address_b) if address_a and address_b else 0
    address = 20 * address_ratio / 100 if address_ratio >= 70 else 0

    phone_a = normalize_phone(firm.get("phone"))
    phone_b = normalize_phone(candidate.get("phone"))
    phone_match = bool(phone_a and phone_b and phone_a == phone_b)

    zip_a = normalize_zip(firm.get("zip_code"))
    zip_b = normalize_zip(candidate.get("zip_code"))
    zip_match = bool(zip_a and zip_b and zip_a == zip_b)

    confirmed = bool(candidate.get("identity_confirmed"))
    phone_score = 15 if phone_match else 0
    zip_score = 10 if zip_match else 0
    score = round(
        min(100, name_score + location + address + phone_score + zip_score + (10 if confirmed else 0)),
        2,
    )

    corroborators = sum((city_match, address >= 18, phone_match, zip_match, confirmed))
    strong_exact_identity = name_ratio >= 99 and city_match and corroborators >= 2
    strong_verified_identity = name_ratio >= 95 and corroborators >= 2 and (address >= 18 or phone_match or zip_match)
    auto_accept = (
        (score >= 85 and name_score >= 34 and (city_match or address >= 14 or phone_match or zip_match or confirmed))
        or strong_exact_identity
        or strong_verified_identity
    )

    return {
        "url": url,
        "domain": registrable_domain(url),
        "score": score,
        "evidence": {
            "name_similarity": round(name_score, 2),
            "name_similarity_percent": round(name_ratio, 2),
            "city_match": city_match,
            "state_match": state_match,
            "address_score": round(address, 2),
            "phone_match": phone_match,
            "zip_match": zip_match,
            "identity_confirmed": confirmed,
        },
        "auto_accept": auto_accept,
        "auto_skip_reason": None if auto_accept else "insufficient_identity_evidence",
    }

class DomainProvider:
    name = "base"
    def find(self, firm): return []

class OpenStreetMapProvider(DomainProvider):
    name = "osm_overpass"
    def find(self, firm):
        if not settings.osm_enabled or not firm.get("city") or not firm.get("name"): return []
        esc = lambda s: re.sub(r'["\\\\]', "", str(s))[:100]
        city, name = esc(firm["city"]), esc(firm["name"])
        q = f'''[out:json][timeout:15];area["name"="{city}"]["boundary"="administrative"]->.a;(node(area.a)["office"="lawyer"]["name"~"{name}",i];way(area.a)["office"="lawyer"]["name"~"{name}",i];relation(area.a)["office"="lawyer"]["name"~"{name}",i];);out center tags;'''
        wait = settings.osm_min_request_interval_seconds - (time.monotonic() - getattr(self,"last",0))
        if wait > 0: time.sleep(wait)
        try:
            self.last = time.monotonic()
            resp = httpx.post(settings.osm_overpass_url,data={"data":q},timeout=20,
                              headers={"User-Agent":settings.crawl_user_agent})
            resp.raise_for_status()
            out=[]
            for item in resp.json().get("elements",[]):
                tags=item.get("tags",{})
                site=tags.get("contact:website") or tags.get("website")
                if site: out.append({"name":tags.get("name",""),"website":site,"city":city,
                    "state":tags.get("addr:state"),"address":" ".join(str(tags.get(k,"")) for k in ("addr:housenumber","addr:street","addr:postcode")).strip(),
                    "phone":tags.get("contact:phone") or tags.get("phone"),"source":self.name})
            return out
        except (httpx.HTTPError,ValueError) as exc:
            log.warning("OSM lookup failed for %s: %s",name,exc); return []

class ConfiguredSearchProvider(DomainProvider):
    name = "configured_search_api"
    def find(self, firm):
        if not settings.domain_search_api_url: return []
        headers={"User-Agent":settings.crawl_user_agent}
        if settings.domain_search_api_key: headers["Authorization"]=f"Bearer {settings.domain_search_api_key}"
        try:
            r=httpx.get(settings.domain_search_api_url,params={"q":" ".join(str(firm.get(k) or "") for k in ("name","city","state"))},headers=headers,timeout=15)
            r.raise_for_status(); data=r.json()
            rows=data if isinstance(data,list) else data.get("results",data.get("candidates",[]))
            return [dict(x,source=self.name) for x in rows if isinstance(x,dict)]
        except (httpx.HTTPError,ValueError) as exc:
            log.warning("Domain search provider failed: %s",exc); return []

def discover_candidates(firm):
    found=[]
    for provider in (OpenStreetMapProvider(),ConfiguredSearchProvider()):
        for row in provider.find(firm):
            scored=score_domain_candidate(firm,row)
            if scored: found.append((scored,row.get("source",provider.name)))
    return sorted(found,key=lambda x:x[0]["score"],reverse=True)
