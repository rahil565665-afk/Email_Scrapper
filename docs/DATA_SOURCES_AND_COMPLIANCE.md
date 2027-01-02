# Data sources, provenance, and responsible use

This document describes what the pipeline obtains from each source and what it does not establish. Public availability is not blanket authorization for every downstream use.

## 1. Official New York attorney registration data

Primary dataset: **NYS Attorney Registrations**, dataset ID `eqw2-r5nb`.

- Landing page: https://data.ny.gov/d/eqw2-r5nb
- CSV API: https://data.ny.gov/resource/eqw2-r5nb.csv
- The collector requests ordered pages of 50,000 rows and validates the expected schema.
- The source contains attorney registration and office/company fields, not firm website URLs or email addresses.
- The NYS canonicalizer preserves the source row and maps attorney name, registration number, company, street, city, state, ZIP, phone, status, and admission year into application fields.
- The NYS office filter currently requires a company/office name and state = NY. It does not currently exclude inactive/suspended status values. The status is retained as source data; do not assume every imported attorney is currently active.

The project groups records at office level. Multiple attorneys at the same named company and address can share one `Firm` while retaining separate attorney/source records.

## 2. OpenStreetMap / Geofabrik

The statewide website-enrichment source is the New York OSM PBF extract:

- Geofabrik download page: https://download.geofabrik.de/north-america/us/new-york.html
- Configured download URL: `NYS_OSM_PBF_URL`
- OSM copyright and attribution: https://www.openstreetmap.org/copyright

The PBF is streamed with PyOsmium, filtering lawyer-office objects (notably `office=lawyer`) and examining contributed tags such as name, address, phone, website and contact fields.

OSM is volunteer-contributed map data. It is incomplete, may be stale, may omit a website, and may include offices that do not map cleanly to a NYS company record. Matching is evidence-based: strong, unique matches are accepted automatically; weak and ambiguous matches are marked `auto_skipped` with their evidence and reason. No manual approval is required.

The downloaded extract is under the Open Database License (ODbL). Preserve required attribution and assess ODbL obligations before redistributing derived databases or datasets. Review the dataset and source terms before commercial reuse.

## 3. Optional discovery/enrichment providers

These are optional and not required for the core NYS + Geofabrik flow:

- Overpass API: optional city/name-based lookup, enabled via `OSM_ENABLED`.
- Configured JSON search provider: administrator-supplied endpoint and optional API key.
- Common Crawl index: optional URL-index seeding for domains already marked verified. Configure an explicit current index endpoint and maximum URL count.

The application does not scrape search-engine result pages. Do not introduce scraping of provider pages, CAPTCHA bypass, login bypass, paywall bypass, or proxy rotation as a shortcut.

## 4. Website crawling policy

The crawler should only visit accepted/verified firm domains and should:

- respect `robots.txt` and applicable site restrictions;
- remain on the verified domain and validate every redirect hop;
- block localhost, private, link-local, reserved, and otherwise non-public IP destinations;
- reject URL credentials, IP-literal destinations, unsupported schemes, and non-standard ports;
- use configured request timeouts, delay, maximum pages/depth, redirect count, and response-size limits;
- honor transient failure/retry behavior rather than evade rate limits;
- collect only publicly displayed professional business contact data.

These controls are security and source-respect requirements, not optional performance details. Preserve or strengthen them when changing crawler code. Do not lower automatic identity thresholds just to increase crawl volume.

## 5. Email data and validation semantics

The email extractor recognizes `mailto:` links, JSON-LD, visible page text, common textual obfuscations, Cloudflare email-protection attributes, selected contact/accessibility metadata attributes, decoded HTML source markup, and text extracted from bounded public PDFs. Each observation should retain the firm and source-page evidence needed to explain where an address was found. This improves coverage but cannot guarantee a result from sites that do not publish an address, block automated access, or only render contact data dynamically in a browser.

Validation is limited to:
- email syntax;
- DNS resolution;
- MX/Null MX status.

There is no SMTP mailbox probing. The public results view and CSV select at most one address per registrable website, and only when syntax is valid, DNS resolves, and an explicit MX record exists. General business contacts are preferred over client-intake, departmental, and named-professional addresses. A positive MX check means the domain advertises mail routing; it does not confirm that a particular mailbox exists, accepts mail, or will deliver a message. This is domain-level verification, not mailbox-level verification.

An email address may be shared by more than one firm. Preserve the source evidence for each firm association. Suppressed addresses must be excluded from the export.

OSM may contain an `email` tag. Current enrichment metrics report whether such tags were seen, but that metric should not be interpreted as an email record stored in the application's `Email`/`EmailObservation` tables. Persisting OSM email tags would require an explicit implementation that stores source attribution and is covered by tests.

Social-network profiles and common legal-directory sites are excluded from automatically discovered firm websites. Explicit website/domain columns supplied in an upload are treated as supplied sources; independently discovered candidates must pass the evidence rules.

## 6. Marketing and regulatory considerations

Before using exported addresses for outreach, assess applicable laws and rules, including CAN-SPAM and any relevant state, international, privacy, source-license, and platform requirements. Maintain suppression requests and honor them across future exports. Do not represent the dataset as verified deliverable mailboxes or imply that every attorney/firm has consented to marketing.

This document is engineering context, not legal advice. The operator is responsible for reviewing current source terms and the rules applicable to the intended use.
