import logging, re, time
import httpx
from rapidfuzz.fuzz import token_set_ratio
from app.config import settings
from app.normalize import normalize_address, normalize_phone, normalize_url, registrable_domain

log = logging.getLogger(__name__)

def score_domain_candidate(firm: dict, candidate: dict):
    url = normalize_url(candidate.get("website") or candidate.get("url"))
    if not url:
        return None
    name = str(firm.get("name") or "")
    other = str(candidate.get("name") or "")
    name_score = token_set_ratio(name, other) * .40 if name and other else 0
    city_match = bool(firm.get("city") and candidate.get("city") and str(firm["city"]).casefold() == str(candidate["city"]).casefold())
    state_match = bool(firm.get("state") and candidate.get("state") and str(firm["state"]).casefold() == str(candidate["state"]).casefold())
    location = 15 if city_match and (state_match or not candidate.get("state")) else 0
    address_a, address_b = normalize_address(firm.get("address")), normalize_address(candidate.get("address"))
    address = 20 * token_set_ratio(address_a, address_b) / 100 if address_a and address_b and token_set_ratio(address_a,address_b) >= 70 else 0
    phone_a, phone_b = normalize_phone(firm.get("phone")), normalize_phone(candidate.get("phone"))
    phone = 15 if phone_a and phone_a == phone_b else 0
    confirmed = bool(candidate.get("identity_confirmed"))
    score = round(min(100, name_score + location + address + phone + (10 if confirmed else 0)), 2)
    corroborated = city_match or address >= 14 or phone == 15 or confirmed
    return {"url":url,"domain":registrable_domain(url),"score":score,
            "evidence":{"name_similarity":round(name_score,2),"city_match":city_match,"state_match":state_match,
                        "address_score":round(address,2),"phone_match":bool(phone),"identity_confirmed":confirmed},
            "auto_accept":score >= 85 and name_score >= 34 and corroborated}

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
