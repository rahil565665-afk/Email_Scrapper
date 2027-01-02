import os
from functools import lru_cache
from urllib.parse import unquote, urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Law Firm Email Discovery"
    environment: str = "development"
    admin_api_token: str = ""
    dashboard_password: str = ""
    dashboard_session_secret: str = ""
    dashboard_session_seconds: int = 28800
    database_url: str = "postgresql+psycopg://scraper:scraper@localhost:5432/scraper"
    import_dir: str = "./data/imports"
    # True only when the API and crawler workers mount the same persistent directory.
    import_storage_shared: bool = False

    worker_poll_seconds: float = 2.0
    worker_lease_seconds: int = 300
    worker_heartbeat_seconds: int = 30
    worker_max_attempts: int = 5
    import_batch_size: int = 500
    max_import_bytes: int = 536_870_912

    crawl_max_pages: int = 20
    crawl_max_depth: int = 3
    crawl_request_delay_seconds: float = 1.0
    crawl_timeout_seconds: float = 15.0
    # Try the homepage/contact paths first; only consult the sitemap when
    # those fast, high-signal pages have not produced an MX-verified address.
    crawl_fast_page_limit: int = 4
    crawl_max_page_requests_per_site: int = 8
    crawl_sitemap_timeout_seconds: float = 4.0
    crawl_sitemap_max_documents: int = 2
    crawl_sitemap_max_urls: int = 50
    crawl_sitemap_max_contact_urls: int = 8
    crawl_max_response_bytes: int = 3_145_728
    crawl_pdf_max_pages: int = 25
    crawl_max_redirects: int = 5
    crawl_user_agent: str = "LawFirmResearchBot/1.0 (+mailto:operator@example.com)"
    crawl_global_concurrency: int = 10

    osm_enabled: bool = False
    osm_overpass_url: str = "https://overpass-api.de/api/interpreter"
    osm_min_request_interval_seconds: float = 3.0
    domain_search_api_url: str = ""
    domain_search_api_key: str = ""
    common_crawl_index_url: str = ""
    common_crawl_max_urls: int = 100
    # Official New York public-data enrichment. No paid API key is required.
    nys_soda_app_token: str = ""
    nys_osm_pbf_url: str = "https://download.geofabrik.de/north-america/us/new-york-latest.osm.pbf"

    @model_validator(mode="after")
    def validate_local_production_stack(self):
        # Vercel is supported for the password-protected control plane only.
        # Its environment is intentionally not required to have local Docker
        # storage or a long-running worker.
        is_vercel = os.getenv("VERCEL", "").strip() == "1" or bool(os.getenv("VERCEL_URL"))
        if self.environment.casefold() == "production" and not is_vercel:
            if len(self.admin_api_token) < 32 or "replace-with" in self.admin_api_token.casefold():
                raise ValueError("Set a unique ADMIN_API_TOKEN of at least 32 characters in .env.")
            if len(self.dashboard_password) < 12 or "replace-with" in self.dashboard_password.casefold():
                raise ValueError("Set a unique DASHBOARD_PASSWORD of at least 12 characters in .env.")
            if len(self.dashboard_session_secret) < 32 or "replace-with" in self.dashboard_session_secret.casefold():
                raise ValueError("Set a unique DASHBOARD_SESSION_SECRET of at least 32 characters in .env.")
            database = urlsplit(self.database_url.strip())
            database_password = unquote(database.password or "")
            if (
                database.scheme not in {"postgres", "postgresql", "postgresql+psycopg"}
                or not database.hostname
                or not database.username
                or not database.path.strip("/")
                or len(database_password) < 16
                or "replace-with" in database_password.casefold()
                or "change-me" in database_password.casefold()
            ):
                raise ValueError(
                    "DATABASE_URL must point to PostgreSQL and use a non-placeholder password of at least 16 characters."
                )
            if "mailto:" not in self.crawl_user_agent.casefold() or "@example.com" in self.crawl_user_agent.casefold():
                raise ValueError("Set CRAWL_USER_AGENT with a monitored, real operator email address.")
            if not self.import_storage_shared:
                raise ValueError(
                    "IMPORT_STORAGE_SHARED must be true when running the local production API/worker stack."
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
