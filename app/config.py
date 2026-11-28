"""
Environment-driven configuration.

Only DEVELOPER / DEPLOYMENT settings live here (credentials, connection
strings, file paths). Ordinary BUSINESS settings (currency, thresholds,
fee assumptions, etc.) live in the database and are configured entirely
through Discord (see app.services.config_service).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Discord -----------------------------------------------------
    discord_bot_token: str = ""
    discord_guild_id: Optional[int] = None  # if set, slash commands sync instantly to this guild (dev)

    # A comma separated list of Discord user IDs that are allowed to use the
    # bot *before* any admin has been configured via /config users. This is
    # only used to bootstrap the very first admin. After that, authorized
    # users are managed from the `authorized_users` DB table.
    discord_bootstrap_admin_ids: str = ""

    # --- Database ------------------------------------------------------
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/iphoneflip"
    # Sync URL used only by Alembic migrations.
    database_url_sync: str = "postgresql+psycopg2://postgres:postgres@localhost:5432/iphoneflip"

    # --- eBay ------------------------------------------------------------
    ebay_env: str = "SANDBOX"  # SANDBOX | PRODUCTION
    ebay_client_id: str = ""
    ebay_client_secret: str = ""
    ebay_redirect_uri: str = ""
    # Refresh token obtained via the one-time OAuth setup script
    # (scripts/ebay_oauth_setup.py). Ongoing operation only needs this.
    ebay_refresh_token: str = ""
    ebay_marketplace_id: str = "EBAY_GB"

    # --- Vinted ------------------------------------------------------------
    # Vinted has no public API, so this is a scraper (see app/integrations/vinted). It is OFF
    # unless VINTED_ENABLED=true, and by default it refuses to run without a proxy so your own
    # home IP is never the one that gets flagged.
    vinted_enabled: bool = False
    vinted_domain: str = "www.vinted.co.uk"
    vinted_api_host: str = ""              # blank = derive (www.vinted.co.uk -> api.vinted.co.uk). Since Sept 2026 search lives on the api. host
    vinted_proxy_urls: str = ""            # comma separated: http://user:pass@host:port
    vinted_require_proxy: bool = True
    vinted_catalog_ids: str = ""           # optional category filter, comma separated (blank = search text only)
    vinted_scan_interval_minutes: int = 15  # 0 = never scan Vinted automatically
    vinted_min_request_interval_seconds: float = 6.0
    vinted_results_per_query: int = 40
    vinted_max_detail_lookups_per_scan: int = 8   # listing-page fetches (to read descriptions) per scan

    # --- Browser extension (the "Bought" button on Vinted / eBay / Facebook ...) --------------
    # A small HTTP API inside the bot process that the Chrome extension talks to. OFF unless
    # EXTENSION_API_KEY is set (24+ characters; generate one with `openssl rand -hex 24`).
    extension_api_key: str = ""
    extension_api_host: str = "0.0.0.0"
    extension_api_port: int = 8787
    # Which Discord user the bot records as the buyer for extension imports. Blank = the first
    # id in DISCORD_BOOTSTRAP_ADMIN_IDS.
    extension_discord_user_id: Optional[int] = None
    # Where saved listing photos live (a Docker volume). Kept until the phone is sold; see docs/BROWSER_EXTENSION.md.
    extension_photo_dir: str = "/data/listing_photos"
    extension_photos_per_listing: int = 6
    extension_part_photo_days: int = 30    # part-order photos are deleted this long after the order is received

    # --- Google Sheets ----------------------------------------------------
    google_service_account_file: str = "/run/secrets/google_service_account.json"
    google_sheets_spreadsheet_id: str = ""

    # --- App behaviour -----------------------------------------------------
    log_level: str = "INFO"
    environment: str = "development"  # development | production
    timezone: str = "Europe/London"

    # Background job intervals (minutes)
    ebay_sync_interval_minutes: int = 15
    sheets_sync_interval_minutes: int = 10
    pricing_sync_interval_days: int = 7
    deal_scan_interval_minutes: int = 30   # 0 = no automatic deal alerts

    @property
    def ebay_configured(self) -> bool:
        return bool(self.ebay_client_id and self.ebay_client_secret and self.ebay_refresh_token)

    @property
    def ebay_buy_apis_configured(self) -> bool:
        """eBay's Buy APIs (Browse, Marketplace Insights - used for pricing
        lookups) authenticate with an application-level client-credentials
        token, not the user-consented refresh token that the Sell APIs
        (listings, orders) need. So pricing features can work even before
        the one-time Sell OAuth setup script has been run."""
        return bool(self.ebay_client_id and self.ebay_client_secret)

    @property
    def vinted_proxy_list(self) -> list[str]:
        return [p.strip() for p in self.vinted_proxy_urls.split(",") if p.strip()]

    @property
    def vinted_catalog_id_list(self) -> list[str]:
        return [c.strip() for c in self.vinted_catalog_ids.split(",") if c.strip()]

    @property
    def vinted_configured(self) -> bool:
        """Enabled, and (unless explicitly allowed) routed through at least one proxy."""
        if not self.vinted_enabled:
            return False
        return bool(self.vinted_proxy_list) or not self.vinted_require_proxy

    @field_validator("extension_discord_user_id", mode="before")
    @classmethod
    def _blank_means_unset(cls, value):
        """`EXTENSION_DISCORD_USER_ID=` (left blank in .env) means "not set", not "an invalid number"."""
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def extension_actor_id(self) -> Optional[int]:
        """The Discord id extension imports are recorded under."""
        if self.extension_discord_user_id:
            return self.extension_discord_user_id
        ids = self.bootstrap_admin_id_list
        return ids[0] if ids else None

    @property
    def extension_api_configured(self) -> bool:
        return len(self.extension_api_key.strip()) >= 24 and self.extension_actor_id is not None

    @property
    def sheets_configured(self) -> bool:
        if not self.google_sheets_spreadsheet_id:
            return False
        path = Path(self.google_service_account_file)
        # Docker silently creates an empty directory at a bind-mount target
        # when the host file doesn't exist yet, so `.exists()` alone isn't
        # enough - require an actual, parseable service-account JSON file.
        if not path.is_file():
            return False
        try:
            with path.open() as f:
                data = json.load(f)
            return data.get("type") == "service_account" and "private_key" in data
        except (json.JSONDecodeError, OSError):
            return False

    @property
    def bootstrap_admin_id_list(self) -> list[int]:
        raw = self.discord_bootstrap_admin_ids.strip()
        if not raw:
            return []
        return [int(x) for x in raw.split(",") if x.strip()]


settings = Settings()
