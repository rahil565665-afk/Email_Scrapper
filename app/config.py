from functools import lru_cache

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

    crawl_max_pages: int = 8
    crawl_max_depth: int = 2
    crawl_request_delay_seconds: float = 2.0
    crawl_timeout_seconds: float = 15.0
    crawl_max_response_bytes: int = 3_145_728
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


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
