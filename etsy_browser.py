"""Etsy Browser Automation - Manage Etsy shops via internal API + Playwright.

No official API keys needed. Uses cookie-based auth from Chrome DevTools exports.

Two modes:
- **API mode** (httpx): Fast path for all CRUD operations. No browser needed.
- **Browser mode** (Playwright): Fallback for page scraping and form filling.

Setup:
    1. pip install etsy-browser
    2. Copy config.example.toml to config.toml and add your shop details
    3. Export cookies from Chrome DevTools for your Etsy shop
    4. Run: etsy-browser check-sessions

Usage:
    # Check all shop sessions
    etsy-browser check-sessions

    # Import cookies for a shop
    etsy-browser import-cookies my_shop

    # Python API
    from etsy_browser import EtsyAPI, load_config
    config = load_config()
    api = EtsyAPI(config.get_shop("my_shop"))
    listings = api.get_listings(state="active")
"""

import asyncio
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, UTC
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

logger = logging.getLogger("etsy_browser")

# Soft import for Playwright
try:
    from playwright.async_api import (
        async_playwright,
        BrowserContext,
        Page,
        TimeoutError as PlaywrightTimeout,
    )

    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False

# Soft import for httpx
try:
    import httpx

    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False

# =============================================================================
# CONFIGURATION
# =============================================================================

# Defaults (overridable via config.toml or environment variables)
_DEFAULT_COOKIES_DIR = Path.home() / ".etsy-browser" / "cookies"
_DEFAULT_PROFILES_DIR = Path.home() / ".etsy-browser" / "profiles"
_DEFAULT_SCREENSHOTS_DIR = Path("/tmp/etsy_screenshots")

# Module-level config (set by load_config())
COOKIES_DIR = _DEFAULT_COOKIES_DIR
BROWSER_PROFILES_DIR = _DEFAULT_PROFILES_DIR
SCREENSHOTS_DIR = _DEFAULT_SCREENSHOTS_DIR

# Rate limiting defaults
MAX_LISTING_CREATE_PER_HOUR = 10
MIN_CREATE_INTERVAL_SEC = 60

# Etsy URLs
ETSY_BASE = "https://www.etsy.com"
ETSY_SIGNIN = f"{ETSY_BASE}/signin"
ETSY_DASHBOARD = f"{ETSY_BASE}/your/shops/me/dashboard"
ETSY_LISTINGS = f"{ETSY_BASE}/your/shops/me/tools/listings"
ETSY_CREATE_LISTING = f"{ETSY_BASE}/your/shops/me/tools/listings/create"
ETSY_ORDERS = f"{ETSY_BASE}/your/orders/sold"

SAME_SITE_MAP = {
    "no_restriction": "None",
    "lax": "Lax",
    "strict": "Strict",
    "unspecified": "Lax",
    "none": "None",
}

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
window.chrome = { runtime: {} };
const originalQuery = window.navigator.permissions.query;
window.navigator.permissions.query = (parameters) => (
    parameters.name === 'notifications' ?
        Promise.resolve({ state: Notification.permission }) :
        originalQuery(parameters)
);
"""

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# =============================================================================
# SHOP CONFIGURATION
# =============================================================================

# Shops dict - populated by load_config() or add_shop()
SHOPS: dict[str, str] = {}
DEFAULT_SHOP: str = ""


@dataclass
class EtsyShopConfig:
    alias: str
    name: str
    cookie_file: Path
    profile_dir: Path

    @classmethod
    def from_alias(cls, alias: str) -> "EtsyShopConfig":
        alias = alias.lower()
        if alias not in SHOPS:
            raise ValueError(f"Unknown shop alias '{alias}'. Valid: {list(SHOPS.keys())}")
        name = SHOPS[alias]
        return cls(
            alias=alias,
            name=name,
            cookie_file=COOKIES_DIR / f"etsy-{alias}.json",
            profile_dir=BROWSER_PROFILES_DIR / f"etsy-{alias}",
        )


@dataclass
class EtsyConfig:
    """Full configuration loaded from config.toml or environment."""
    shops: dict[str, str] = field(default_factory=dict)
    default_shop: str = ""
    cookies_dir: Path = _DEFAULT_COOKIES_DIR
    profiles_dir: Path = _DEFAULT_PROFILES_DIR
    screenshots_dir: Path = _DEFAULT_SCREENSHOTS_DIR
    max_creates_per_hour: int = 10
    min_create_interval_sec: int = 60

    def get_shop(self, alias: str) -> EtsyShopConfig:
        """Get a shop config by alias."""
        alias = alias.lower()
        if alias not in self.shops:
            raise ValueError(f"Unknown shop '{alias}'. Valid: {list(self.shops.keys())}")
        return EtsyShopConfig(
            alias=alias,
            name=self.shops[alias],
            cookie_file=self.cookies_dir / f"etsy-{alias}.json",
            profile_dir=self.profiles_dir / f"etsy-{alias}",
        )

    def get_default_shop(self) -> str:
        """Get the default shop alias."""
        if self.default_shop and self.default_shop in self.shops:
            return self.default_shop
        if self.shops:
            return next(iter(self.shops))
        return ""


def _resolve_path(p: str) -> Path:
    """Resolve ~ and env vars in a path string."""
    return Path(os.path.expanduser(os.path.expandvars(p)))


def load_config(config_path: Optional[str] = None) -> EtsyConfig:
    """Load configuration from config.toml, env vars, or defaults.

    Search order for config.toml:
    1. Explicit config_path argument
    2. ETSY_BROWSER_CONFIG environment variable
    3. ./config.toml (current directory)
    4. ~/.etsy-browser/config.toml

    Environment variables override config.toml:
    - ETSY_SHOPS: comma-separated "alias=name" pairs (e.g., "my_shop=my-etsy-name,shop2=other-name")
    - ETSY_DEFAULT_SHOP: default shop alias
    - ETSY_COOKIES_DIR: cookie directory path
    - ETSY_PROFILES_DIR: browser profiles directory path

    Returns:
        EtsyConfig with all settings applied
    """
    global SHOPS, DEFAULT_SHOP, COOKIES_DIR, BROWSER_PROFILES_DIR, SCREENSHOTS_DIR
    global MAX_LISTING_CREATE_PER_HOUR, MIN_CREATE_INTERVAL_SEC

    config = EtsyConfig()

    # Find config file
    search_paths = []
    if config_path:
        search_paths.append(Path(config_path))
    if env_path := os.environ.get("ETSY_BROWSER_CONFIG"):
        search_paths.append(Path(env_path))
    search_paths.extend([
        Path.cwd() / "config.toml",
        Path.home() / ".etsy-browser" / "config.toml",
    ])

    config_file = None
    for p in search_paths:
        if p.is_file():
            config_file = p
            break

    # Parse TOML if found
    if config_file:
        try:
            # Python 3.11+ has tomllib
            import tomllib
        except ImportError:
            try:
                import tomli as tomllib
            except ImportError:
                # Manual TOML parsing for simple cases
                tomllib = None

        if tomllib:
            with open(config_file, "rb") as f:
                toml_data = tomllib.load(f)
        else:
            # Fallback: simple line-by-line TOML parser for basic config
            toml_data = _parse_simple_toml(config_file)

        # Paths
        paths = toml_data.get("paths", {})
        if p := paths.get("cookies_dir"):
            config.cookies_dir = _resolve_path(p)
        if p := paths.get("profiles_dir"):
            config.profiles_dir = _resolve_path(p)
        if p := paths.get("screenshots_dir"):
            config.screenshots_dir = _resolve_path(p)

        # Rate limits
        rl = toml_data.get("rate_limits", {})
        if v := rl.get("max_creates_per_hour"):
            config.max_creates_per_hour = int(v)
        if v := rl.get("min_create_interval_sec"):
            config.min_create_interval_sec = int(v)

        # Defaults
        defaults = toml_data.get("defaults", {})
        if v := defaults.get("shop"):
            config.default_shop = v

        # Shops
        shops = toml_data.get("shops", {})
        for alias, shop_data in shops.items():
            if isinstance(shop_data, dict):
                config.shops[alias] = shop_data.get("name", alias)
            elif isinstance(shop_data, str):
                config.shops[alias] = shop_data

        logger.info(f"Loaded config from {config_file}: {len(config.shops)} shops")

    # Environment variable overrides
    if env_shops := os.environ.get("ETSY_SHOPS"):
        config.shops = {}
        for pair in env_shops.split(","):
            pair = pair.strip()
            if "=" in pair:
                alias, name = pair.split("=", 1)
                config.shops[alias.strip()] = name.strip()
    if env_default := os.environ.get("ETSY_DEFAULT_SHOP"):
        config.default_shop = env_default
    if env_cookies := os.environ.get("ETSY_COOKIES_DIR"):
        config.cookies_dir = _resolve_path(env_cookies)
    if env_profiles := os.environ.get("ETSY_PROFILES_DIR"):
        config.profiles_dir = _resolve_path(env_profiles)

    # Apply to module globals
    SHOPS.clear()
    SHOPS.update(config.shops)
    DEFAULT_SHOP = config.get_default_shop()
    COOKIES_DIR = config.cookies_dir
    BROWSER_PROFILES_DIR = config.profiles_dir
    SCREENSHOTS_DIR = config.screenshots_dir
    MAX_LISTING_CREATE_PER_HOUR = config.max_creates_per_hour
    MIN_CREATE_INTERVAL_SEC = config.min_create_interval_sec

    # Ensure directories exist
    COOKIES_DIR.mkdir(parents=True, exist_ok=True)
    BROWSER_PROFILES_DIR.mkdir(parents=True, exist_ok=True)

    return config


def add_shop(alias: str, name: str):
    """Add a shop at runtime without a config file.

    Example:
        add_shop("my_shop", "my-etsy-shop-name")
    """
    global DEFAULT_SHOP
    SHOPS[alias.lower()] = name
    if not DEFAULT_SHOP:
        DEFAULT_SHOP = alias.lower()


def _parse_simple_toml(path: Path) -> dict:
    """Minimal TOML parser for when tomllib/tomli aren't available.

    Handles: strings, integers, booleans, tables, nested tables.
    Does NOT handle: arrays, inline tables, multiline strings.
    """
    data: dict[str, Any] = {}
    current_section: list[str] = []

    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            # Section header
            if line.startswith("[") and line.endswith("]"):
                section = line[1:-1].strip()
                current_section = section.split(".")
                continue

            # Key = value
            if "=" in line:
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip()

                # Parse value
                if val.startswith('"') and val.endswith('"'):
                    parsed = val[1:-1]
                elif val.startswith("'") and val.endswith("'"):
                    parsed = val[1:-1]
                elif val.lower() == "true":
                    parsed = True
                elif val.lower() == "false":
                    parsed = False
                elif val.isdigit():
                    parsed = int(val)
                else:
                    parsed = val

                # Navigate to correct nested dict
                target = data
                for section_key in current_section:
                    target = target.setdefault(section_key, {})
                target[key] = parsed

    return data


# =============================================================================
# EXCEPTIONS
# =============================================================================


class EtsySessionExpiredError(Exception):
    """Raised when Etsy session cookies are expired or invalid."""

    def __init__(self, shop_alias: str):
        self.shop_alias = shop_alias
        super().__init__(
            f"Session expired for '{shop_alias}'. "
            f"Re-export cookies from Chrome DevTools and save to "
            f"{COOKIES_DIR / f'etsy-{shop_alias}.json'}"
        )


class EtsyCookiesMissingError(Exception):
    """Raised when cookie file is missing."""

    def __init__(self, shop_alias: str):
        self.shop_alias = shop_alias
        cookie_path = COOKIES_DIR / f"etsy-{shop_alias}.json"
        super().__init__(
            f"No cookies for '{shop_alias}'. "
            f"Run: etsy-browser import-cookies {shop_alias}\n"
            f"Or save Chrome DevTools cookies to {cookie_path}"
        )


# =============================================================================
# HELPERS
# =============================================================================


async def _human_delay(min_ms: int = 500, max_ms: int = 2000):
    """Random human-like delay between actions."""
    delay = random.randint(min_ms, max_ms) / 1000.0
    await asyncio.sleep(delay)


def _load_cookies(cookie_file: Path) -> list[dict]:
    """Load and normalize cookies from Chrome DevTools JSON export.

    Supports both Chrome DevTools "Copy all as JSON" format and
    Cookie-Editor extension format.
    """
    with open(cookie_file) as f:
        raw = json.load(f)
    cookies = []
    for c in raw:
        cookie: dict[str, Any] = {
            "name": c["name"],
            "value": c["value"],
            "domain": c.get("domain", ".etsy.com"),
            "path": c.get("path", "/"),
        }
        if "expires" in c and c["expires"] and c["expires"] > 0:
            cookie["expires"] = c["expires"]
        if "expirationDate" in c and c["expirationDate"] and c["expirationDate"] > 0:
            cookie["expires"] = c["expirationDate"]
        if "httpOnly" in c:
            cookie["httpOnly"] = c["httpOnly"]
        if "secure" in c:
            cookie["secure"] = c["secure"]
        ss = str(c.get("sameSite", "Lax")).lower()
        cookie["sameSite"] = SAME_SITE_MAP.get(ss, "Lax")
        cookies.append(cookie)
    return cookies


async def _download_image_to_temp(url: str) -> Path:
    """Download an image URL to a temp file. Returns the file path."""
    if not HTTPX_AVAILABLE:
        raise RuntimeError("httpx not installed. Run: pip install httpx")
    async with httpx.AsyncClient(follow_redirects=True, timeout=60) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        suffix = ".png"
        ct = resp.headers.get("content-type", "")
        if "jpeg" in ct or "jpg" in ct:
            suffix = ".jpg"
        elif "webp" in ct:
            suffix = ".webp"
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix, prefix="etsy_img_")
        tmp.write(resp.content)
        tmp.close()
        return Path(tmp.name)


# =============================================================================
# ETSY API (httpx fast path - no browser needed)
# =============================================================================


class EtsyAPI:
    """Direct HTTP API client for Etsy internal endpoints.

    Uses cookies + CSRF nonce for authenticated API calls without Playwright.
    Covers full CRUD: list, get, create, update, delete listings + image upload.

    Endpoints (base: /api/v3/ajax/shop/{shop_id}):
        GET    /listings                        -> list all listings (all states)
        GET    /listings/{id}                   -> single listing (127 fields)
        POST   /listings                        -> create listing
        PATCH  /listings/{id}                   -> update listing fields
        DELETE /listings/{id}                   -> permanently delete listing
        POST   /listings/images                 -> upload image (multipart)
        GET    /sections                        -> shop sections
        GET    /listings/{id}/inventory         -> listing inventory/SKUs

    Example:
        config = EtsyShopConfig.from_alias("my_shop")
        api = EtsyAPI(config)
        result = api.get_listings(state="active")
        api.close()
    """

    # Listing state constants
    STATE_ACTIVE = 0
    STATE_INACTIVE = 1
    STATE_DRAFT = 3
    STATE_REMOVED = 4
    STATE_EXPIRED = 5

    def __init__(self, config: EtsyShopConfig):
        self.config = config
        self._client: Optional[httpx.Client] = None
        self._csrf_nonce: Optional[str] = None
        self._shop_id: Optional[str] = None
        self._nonce_fetched_at: float = 0

    def _ensure_client(self) -> httpx.Client:
        """Create httpx client with cookies if not already created."""
        if not HTTPX_AVAILABLE:
            raise RuntimeError("httpx not installed. Run: pip install httpx")
        if self._client is not None:
            return self._client

        if not self.config.cookie_file.is_file():
            raise EtsyCookiesMissingError(self.config.alias)

        raw_cookies = _load_cookies(self.config.cookie_file)
        jar = httpx.Cookies()
        for c in raw_cookies:
            jar.set(c["name"], c["value"], domain=c.get("domain", ".etsy.com"), path=c.get("path", "/"))

        self._client = httpx.Client(
            cookies=jar,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
            },
            follow_redirects=True,
            timeout=30,
        )
        return self._client

    def _fetch_csrf_and_shop_id(self) -> tuple[str, str]:
        """Fetch CSRF nonce and shop_id from dashboard page.

        CSRF nonce: <meta name="csrf_nonce" content="3:ts:token:hash">
        Shop ID: "shop_id":12345678 in page JSON.
        Cached for 10 minutes.
        """
        if (
            self._csrf_nonce
            and self._shop_id
            and time.time() - self._nonce_fetched_at < 600
        ):
            return self._csrf_nonce, self._shop_id

        client = self._ensure_client()
        resp = client.get(f"{ETSY_BASE}/your/shops/me/dashboard")

        if "/signin" in str(resp.url) or "/join" in str(resp.url):
            raise EtsySessionExpiredError(self.config.alias)

        text = resp.text

        m = re.search(r'name="csrf_nonce" content="([^"]+)"', text)
        if not m:
            raise RuntimeError(f"Could not extract CSRF nonce for {self.config.alias}")
        self._csrf_nonce = m.group(1)

        m2 = re.search(r'"shop_id":(\d{5,})', text)
        if not m2:
            raise RuntimeError(f"Could not extract shop_id for {self.config.alias}")
        self._shop_id = m2.group(1)

        self._nonce_fetched_at = time.time()
        logger.info(f"API: CSRF + shop_id={self._shop_id} for {self.config.alias}")
        return self._csrf_nonce, self._shop_id

    def _api_headers(self, content_type: str = "application/json") -> dict:
        """Build headers for Etsy internal API calls."""
        csrf, _ = self._fetch_csrf_and_shop_id()
        headers = {
            "x-csrf-token": csrf,
            "x-detected-locale": "USD|en-US|US",
            "Accept": "application/json",
        }
        if content_type:
            headers["content-type"] = content_type
        return headers

    def _api_url(self, path: str) -> str:
        """Build full API URL. Path should start with /."""
        _, shop_id = self._fetch_csrf_and_shop_id()
        return f"{ETSY_BASE}/api/v3/ajax/shop/{shop_id}{path}"

    def is_logged_in(self) -> bool:
        """Check if cookies are valid by fetching dashboard."""
        try:
            client = self._ensure_client()
            resp = client.get(f"{ETSY_BASE}/your/shops/me/dashboard")
            return "/signin" not in str(resp.url) and "/join" not in str(resp.url)
        except Exception as e:
            logger.error(f"API login check failed for {self.config.alias}: {e}")
            return False

    @property
    def shop_id(self) -> str:
        """Get the numeric shop ID (fetched from dashboard)."""
        _, sid = self._fetch_csrf_and_shop_id()
        return sid

    # -------------------------------------------------------------------------
    # LISTING CRUD
    # -------------------------------------------------------------------------

    def get_listings(
        self,
        state: str = "active",
        limit: int = 1000,
        offset: int = 0,
        section_id: Optional[int] = None,
    ) -> dict:
        """Get all listings from shop via API.

        The API returns ALL listings regardless of state param.
        Filtering by state is done client-side.

        State mapping:
            active=0 + is_available=True, inactive=1, draft=3, expired=5

        Args:
            state: "active", "inactive", "draft", "expired", "all"
            limit: Max results per page (API max ~1000)
            offset: Pagination offset
            section_id: Filter by shop section (optional)

        Returns:
            dict with listings array
        """
        client = self._ensure_client()

        # Paginate to get all listings (API returns max ~1000 per page)
        all_listings = []
        page_offset = offset
        while True:
            resp = client.get(
                self._api_url("/listings"),
                params={"limit": 1000, "offset": page_offset},
                headers=self._api_headers(),
                timeout=120,
            )
            if resp.status_code != 200:
                return {"success": False, "error": f"API {resp.status_code}: {resp.text[:300]}"}
            page = resp.json()
            if not isinstance(page, list):
                return {"success": False, "error": f"Expected list, got {type(page).__name__}"}
            all_listings.extend(page)
            if len(page) < 1000:
                break  # Last page
            page_offset += 1000
            if len(all_listings) >= limit:
                break

        # Client-side state filter
        state_map = {
            "active": lambda l: l.get("state") == 0 and l.get("is_available") is True,
            "inactive": lambda l: l.get("state") == 1,
            "draft": lambda l: l.get("state") == 3,
            "expired": lambda l: l.get("state") == 5,
            "all": lambda l: True,
        }
        filter_fn = state_map.get(state, state_map["active"])
        filtered = [l for l in all_listings if filter_fn(l)]

        # Optional section filter
        if section_id is not None:
            filtered = [l for l in filtered if l.get("section_id") == section_id]

        # Normalize output
        listings = []
        for l in filtered:
            price = l.get("price", {})
            price_val = price.get("amount") / price.get("divisor", 100) if isinstance(price, dict) else l.get("price")
            listings.append({
                "listing_id": str(l.get("listing_id", "")),
                "title": l.get("title", ""),
                "description": l.get("description", ""),
                "price": price_val,
                "quantity": l.get("quantity"),
                "state": l.get("state"),
                "is_available": l.get("is_available"),
                "tags": l.get("tags", []),
                "section_id": l.get("section_id"),
                "section_name": l.get("section_name", ""),
                "taxonomy_id": l.get("taxonomy_id"),
                "who_made": l.get("who_made"),
                "when_made": l.get("when_made"),
                "is_digital": l.get("is_digital"),
                "url": l.get("url", ""),
                "images": [
                    {"image_id": img.get("image_id"), "url": img.get("url", "")}
                    if isinstance(img, dict) else {"url": img}
                    for img in l.get("listing_images", l.get("images", []))
                ],
                "image_url": l.get("image_url_fullxfull", ""),
                "views": l.get("views"),
                "num_favorers": l.get("num_favorers"),
                "create_date": l.get("create_date"),
                "update_date": l.get("update_date"),
                "ending_date": l.get("ending_date"),
                "should_auto_renew": l.get("should_auto_renew"),
                "featured_rank": l.get("featured_rank"),
            })

        return {
            "success": True,
            "shop": self.config.alias,
            "state": state,
            "count": len(listings),
            "total_in_shop": len(all_listings),
            "listings": listings,
        }

    def get_listing(self, listing_id: str) -> dict:
        """Get full listing data (127 fields) via GET.

        Returns:
            dict with listing details
        """
        client = self._ensure_client()
        resp = client.get(
            self._api_url(f"/listings/{listing_id}"),
            headers=self._api_headers(),
        )

        if resp.status_code != 200:
            return {"success": False, "error": f"API {resp.status_code}: {resp.text[:300]}"}

        l = resp.json()
        price = l.get("price", {})
        price_val = price.get("amount") / price.get("divisor", 100) if isinstance(price, dict) else l.get("price")

        return {
            "success": True,
            "listing": {
                "listing_id": str(l.get("listing_id", listing_id)),
                "title": l.get("title"),
                "description": l.get("description"),
                "tags": l.get("tags", []),
                "price": price_val,
                "quantity": l.get("quantity"),
                "state": l.get("state"),
                "is_available": l.get("is_available"),
                "section_id": l.get("section_id"),
                "section_name": l.get("section_name"),
                "taxonomy_id": l.get("taxonomy_id"),
                "who_made": l.get("who_made"),
                "when_made": l.get("when_made"),
                "is_digital": l.get("is_digital"),
                "materials": l.get("materials", []),
                "should_auto_renew": l.get("should_auto_renew"),
                "url": l.get("url"),
                "views": l.get("views"),
                "num_favorers": l.get("num_favorers"),
                "images": [
                    {
                        "image_id": img.get("image_id"),
                        "url": img.get("url_fullxfull", img.get("url", "")),
                        "alt_text": img.get("alt_text", ""),
                    }
                    if isinstance(img, dict) else {"url": img}
                    for img in l.get("listing_images", l.get("images", []))
                ],
                "image_url": l.get("image_url_fullxfull", ""),
                "create_date": l.get("create_date"),
                "update_date": l.get("update_date"),
                "ending_date": l.get("ending_date"),
            },
        }

    def create_listing(
        self,
        title: str,
        description: str,
        price: float,
        quantity: int = 999,
        tags: Optional[list[str]] = None,
        who_made: str = "i_did",
        when_made: str = "2020_2026",
        taxonomy_id: int = 77,
        is_digital: bool = True,
        is_supply: bool = False,
        section_id: Optional[int] = None,
        state: str = "draft",
    ) -> dict:
        """Create a new listing via POST API.

        Args:
            title: Listing title (max 140 chars)
            description: Full description
            price: Price in USD (e.g., 14.99)
            quantity: Available quantity
            tags: List of tags (max 13, each max 20 chars)
            who_made: "i_did", "someone_else", "collective"
            when_made: "2020_2026", "before_2020", etc.
            taxonomy_id: Category ID (e.g., 6048 for Mugs)
            is_digital: True for digital downloads
            is_supply: True if it's a craft supply
            section_id: Shop section ID (optional)
            state: "draft" or "active"

        Returns:
            dict with listing_id and full listing data
        """
        client = self._ensure_client()

        payload: dict[str, Any] = {
            "title": title[:140],
            "description": description,
            "price": f"{price:.2f}",
            "quantity": quantity,
            "who_made": who_made,
            "when_made": when_made,
            "taxonomy_id": taxonomy_id,
            "is_digital": is_digital,
            "is_supply": is_supply,
            "tags": [t[:20] for t in (tags or [])[:13]],
            "state": state,
        }
        if section_id is not None:
            payload["section_id"] = section_id

        resp = client.post(
            self._api_url("/listings"),
            json=payload,
            headers=self._api_headers(),
        )

        if resp.status_code not in (200, 201):
            return {"success": False, "error": f"API {resp.status_code}: {resp.text[:500]}"}

        l = resp.json()
        return {
            "success": True,
            "listing_id": str(l.get("listing_id", "")),
            "title": l.get("title"),
            "state": l.get("state"),
            "url": l.get("url", ""),
            "status": "draft" if l.get("state") == 3 else "active",
        }

    def update_listing(self, listing_id: str, **fields) -> dict:
        """Update listing fields via PATCH.

        Supported fields: title, description, tags, price (USD string),
            quantity, section_id, state ("active"/"inactive"/"draft"),
            materials, should_auto_renew, who_made, when_made, taxonomy_id.

        Returns:
            dict with success and updated listing data
        """
        client = self._ensure_client()

        payload: dict[str, Any] = {}

        if "title" in fields:
            payload["title"] = fields["title"][:140]
        if "description" in fields:
            payload["description"] = fields["description"]
        if "tags" in fields:
            payload["tags"] = [t[:20] for t in fields["tags"][:13]]
        if "price" in fields:
            payload["price"] = f"{float(fields['price']):.2f}"
        if "quantity" in fields:
            payload["quantity"] = int(fields["quantity"])
        if "section_id" in fields:
            payload["section_id"] = fields["section_id"]
        if "state" in fields:
            payload["state"] = fields["state"]
        if "materials" in fields:
            payload["materials"] = fields["materials"]
        if "should_auto_renew" in fields:
            payload["should_auto_renew"] = fields["should_auto_renew"]
        if "who_made" in fields:
            payload["who_made"] = fields["who_made"]
        if "when_made" in fields:
            payload["when_made"] = fields["when_made"]
        if "taxonomy_id" in fields:
            payload["taxonomy_id"] = fields["taxonomy_id"]

        resp = client.patch(
            self._api_url(f"/listings/{listing_id}"),
            json=payload,
            headers=self._api_headers(),
        )

        if resp.status_code != 200:
            return {"success": False, "error": f"API {resp.status_code}: {resp.text[:300]}"}

        l = resp.json()
        return {
            "success": True,
            "listing_id": str(l.get("listing_id", listing_id)),
            "updated_fields": list(fields.keys()),
            "title": l.get("title"),
        }

    def delete_listing(self, listing_id: str) -> dict:
        """Permanently delete a listing via DELETE.

        Returns 204 No Content on success.
        """
        client = self._ensure_client()
        resp = client.delete(
            self._api_url(f"/listings/{listing_id}"),
            headers=self._api_headers(),
        )

        if resp.status_code == 204:
            return {"success": True, "listing_id": listing_id, "action": "deleted"}
        return {"success": False, "error": f"API {resp.status_code}: {resp.text[:300]}"}

    def deactivate_listing(self, listing_id: str) -> dict:
        """Deactivate a listing (set state to inactive)."""
        return self.update_listing(listing_id, state="inactive")

    def upload_image(
        self,
        listing_id: str,
        image_path: str,
        rank: int = 1,
    ) -> dict:
        """Upload an image to a listing via multipart POST.

        Args:
            listing_id: Listing to attach image to
            image_path: Local file path to JPEG/PNG image
            rank: Image position (1-10, 1=primary)

        Returns:
            dict with image_id and URL variants
        """
        client = self._ensure_client()
        path = Path(image_path)
        if not path.is_file():
            return {"success": False, "error": f"Image file not found: {image_path}"}

        # Determine content type
        suffix = path.suffix.lower()
        ct_map = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
        content_type = ct_map.get(suffix, "image/jpeg")

        with open(path, "rb") as f:
            resp = client.post(
                self._api_url("/listings/images"),
                files={"image": (path.name, f, content_type)},
                data={"listing_id": str(listing_id), "rank": str(rank)},
                headers=self._api_headers(content_type=""),  # let httpx set multipart boundary
            )

        if resp.status_code not in (200, 201):
            return {"success": False, "error": f"API {resp.status_code}: {resp.text[:300]}"}

        img = resp.json()
        return {
            "success": True,
            "image_id": img.get("image_id"),
            "listing_id": listing_id,
            "rank": rank,
            "url": img.get("url_fullxfull", img.get("url", "")),
        }

    async def upload_image_from_url(self, listing_id: str, image_url: str, rank: int = 1) -> dict:
        """Download image from URL then upload to listing."""
        tmp = await _download_image_to_temp(image_url)
        try:
            return self.upload_image(listing_id, str(tmp), rank)
        finally:
            try:
                tmp.unlink()
            except Exception:
                pass

    # -------------------------------------------------------------------------
    # SHOP INFO
    # -------------------------------------------------------------------------

    def get_sections(self) -> dict:
        """Get all shop sections."""
        client = self._ensure_client()
        resp = client.get(self._api_url("/sections"), headers=self._api_headers())
        if resp.status_code != 200:
            return {"success": False, "error": f"API {resp.status_code}: {resp.text[:300]}"}
        sections = resp.json()
        return {"success": True, "sections": sections}

    def get_inventory(self, listing_id: str) -> dict:
        """Get listing inventory (SKUs, per-channel pricing)."""
        client = self._ensure_client()
        resp = client.get(
            self._api_url(f"/listings/{listing_id}/inventory"),
            headers=self._api_headers(),
        )
        if resp.status_code != 200:
            return {"success": False, "error": f"API {resp.status_code}: {resp.text[:300]}"}
        return {"success": True, "inventory": resp.json()}

    # -------------------------------------------------------------------------
    # BATCH OPERATIONS
    # -------------------------------------------------------------------------

    def batch_update(self, listing_ids: list[str], **fields) -> dict:
        """Update the same fields on multiple listings."""
        results = []
        for lid in listing_ids:
            try:
                r = self.update_listing(lid, **fields)
                results.append(r)
                logger.info(f"API: Updated {lid}: {r.get('success')}")
            except Exception as e:
                results.append({"success": False, "listing_id": lid, "error": str(e)})
            time.sleep(0.3)

        succeeded = sum(1 for r in results if r.get("success"))
        return {
            "success": succeeded == len(listing_ids),
            "total": len(listing_ids),
            "succeeded": succeeded,
            "failed": len(listing_ids) - succeeded,
            "results": results,
        }

    def close(self):
        """Close the httpx client."""
        if self._client:
            self._client.close()
            self._client = None


# =============================================================================
# ETSY SESSION (Playwright browser context)
# =============================================================================


class EtsySession:
    """Per-shop cookie-injected Playwright browser context.

    Used as fallback when API mode isn't sufficient (e.g., complex form filling).
    """

    def __init__(self, config: EtsyShopConfig):
        self.config = config
        self._playwright = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None

    async def start(self) -> BrowserContext:
        """Launch persistent browser context and inject cookies."""
        if not PLAYWRIGHT_AVAILABLE:
            raise RuntimeError(
                "Playwright not installed. Run: pip install 'etsy-browser[browser]' && playwright install chromium"
            )

        if self._context is not None:
            return self._context

        if not self.config.cookie_file.is_file():
            raise EtsyCookiesMissingError(self.config.alias)

        self.config.profile_dir.mkdir(parents=True, exist_ok=True)

        self._playwright = await async_playwright().start()

        self._context = await self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.config.profile_dir),
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-setuid-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--disable-features=IsolateOrigins,site-per-process",
                "--disable-infobars",
            ],
            viewport={"width": 1920, "height": 1080},
            user_agent=USER_AGENT,
            locale="en-US",
            timezone_id="America/Chicago",
            ignore_https_errors=True,
        )

        await self._context.add_init_script(STEALTH_JS)
        await self._inject_cookies()

        logger.info(f"Session started for {self.config.alias} ({self.config.name})")
        return self._context

    async def _inject_cookies(self):
        """Load and inject cookies into the browser context."""
        cookies = _load_cookies(self.config.cookie_file)
        await self._context.add_cookies(cookies)
        logger.info(f"Injected {len(cookies)} cookies for {self.config.alias}")

    async def get_page(self) -> Page:
        """Get the main page (reuse existing or create new)."""
        if self._context is None:
            await self.start()
        if self._page is None or self._page.is_closed():
            self._page = await self._context.new_page()
        return self._page

    async def is_logged_in(self) -> bool:
        """Check if session is valid by navigating to dashboard."""
        try:
            page = await self.get_page()
            await page.goto(ETSY_DASHBOARD, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(2000)
            current_url = page.url
            if "/signin" in current_url or "/join" in current_url:
                return False
            return True
        except Exception as e:
            logger.error(f"Login check failed for {self.config.alias}: {e}")
            return False

    async def navigate(self, url: str, wait_until: str = "domcontentloaded") -> Page:
        """Navigate to URL with session expiry detection."""
        page = await self.get_page()
        await page.goto(url, wait_until=wait_until, timeout=60000)
        await _human_delay(500, 1500)

        if "/signin" in page.url or "/join" in page.url:
            raise EtsySessionExpiredError(self.config.alias)

        return page

    async def _dismiss_popups(self, page: Page):
        """Close cookie banners, modals, and other overlays."""
        popup_selectors = [
            '[data-gdpr-single-choice-accept]',
            'button[aria-label="Accept"]',
            'button:has-text("Accept")',
            'button:has-text("Got it")',
            'button:has-text("OK")',
            '[aria-label="Close"]',
            '.wt-overlay__close',
        ]
        for sel in popup_selectors:
            try:
                btn = page.locator(sel).first
                if await btn.is_visible(timeout=1000):
                    await btn.click()
                    await page.wait_for_timeout(500)
            except Exception:
                pass

    async def close(self):
        """Close browser context."""
        if self._page and not self._page.is_closed():
            await self._page.close()
            self._page = None
        if self._context:
            await self._context.close()
            self._context = None
        if self._playwright:
            await self._playwright.stop()
            self._playwright = None
        logger.info(f"Session closed for {self.config.alias}")


# =============================================================================
# ETSY BROWSER - MAIN CLASS (hybrid API + Playwright)
# =============================================================================


class EtsyBrowser:
    """Main Etsy automation class with API fast path and Playwright fallback.

    Uses EtsyAPI (httpx) for fast reads/updates, Playwright for page scraping and creation.

    Example:
        browser = EtsyBrowser()
        listings = await browser.get_listings("my_shop")
        await browser.close_all()
    """

    def __init__(self):
        self._sessions: dict[str, EtsySession] = {}
        self._api_clients: dict[str, EtsyAPI] = {}
        self._last_create_time: float = 0
        self._creates_this_hour: int = 0
        self._hour_start: float = 0

    def _get_api(self, shop_alias: str) -> EtsyAPI:
        """Get or create an API client for a shop (no browser needed)."""
        alias = shop_alias.lower()
        if alias not in SHOPS:
            raise ValueError(f"Unknown shop '{alias}'. Valid: {list(SHOPS.keys())}")
        if alias not in self._api_clients:
            config = EtsyShopConfig.from_alias(alias)
            self._api_clients[alias] = EtsyAPI(config)
        return self._api_clients[alias]

    async def _get_session(self, shop_alias: str) -> EtsySession:
        """Get or create a session for a shop."""
        alias = shop_alias.lower()
        if alias not in SHOPS:
            raise ValueError(f"Unknown shop '{alias}'. Valid: {list(SHOPS.keys())}")

        if alias not in self._sessions:
            config = EtsyShopConfig.from_alias(alias)
            self._sessions[alias] = EtsySession(config)
            await self._sessions[alias].start()

        return self._sessions[alias]

    def _check_rate_limit(self):
        """Enforce rate limiting on listing creation."""
        now = time.time()

        if now - self._hour_start > 3600:
            self._creates_this_hour = 0
            self._hour_start = now

        if self._creates_this_hour >= MAX_LISTING_CREATE_PER_HOUR:
            raise RuntimeError(
                f"Rate limit: {MAX_LISTING_CREATE_PER_HOUR} listings/hour exceeded. "
                f"Wait {int(3600 - (now - self._hour_start))}s."
            )

        elapsed = now - self._last_create_time
        if elapsed < MIN_CREATE_INTERVAL_SEC and self._last_create_time > 0:
            wait = MIN_CREATE_INTERVAL_SEC - elapsed
            raise RuntimeError(f"Rate limit: wait {int(wait)}s between listing creations.")

    def _record_create(self):
        """Record a listing creation for rate limiting."""
        self._last_create_time = time.time()
        self._creates_this_hour += 1

    # -------------------------------------------------------------------------
    # LISTING OPERATIONS (API first, Playwright fallback)
    # -------------------------------------------------------------------------

    async def create_listing(
        self,
        shop: str,
        title: str,
        description: str,
        tags: list[str],
        price: float,
        images: Optional[list[str]] = None,
        quantity: int = 999,
        who_made: str = "i_did",
        when_made: str = "made_to_order",
        publish: bool = False,
        taxonomy_id: int = 77,
        is_digital: bool = True,
        section_id: Optional[int] = None,
    ) -> dict:
        """Create a new listing. API fast path with Playwright fallback.

        Args:
            shop: Shop alias
            title: Listing title (max 140 chars)
            description: Full listing description
            tags: List of tags (max 13, each max 20 chars)
            price: Price in USD
            images: List of image URLs or local file paths (optional)
            quantity: Available quantity (default 999)
            publish: False=draft (default), True=publish immediately
            taxonomy_id: Category ID
            is_digital: True for digital downloads
            section_id: Shop section ID (optional)

        Returns:
            dict with success, listing_id, url, status, _via
        """
        self._check_rate_limit()
        title = title[:140]
        tags = [t[:20] for t in tags[:13]]
        images = images or []

        # API fast path
        if HTTPX_AVAILABLE:
            try:
                api = self._get_api(shop)
                state = "active" if publish else "draft"
                result = api.create_listing(
                    title=title, description=description, price=price,
                    quantity=quantity, tags=tags, who_made=who_made,
                    when_made=when_made, taxonomy_id=taxonomy_id,
                    is_digital=is_digital, section_id=section_id, state=state,
                )
                if result.get("success") and images:
                    listing_id = result["listing_id"]
                    for rank, img_source in enumerate(images, 1):
                        if img_source.startswith(("http://", "https://")):
                            tmp = await _download_image_to_temp(img_source)
                            img_path = str(tmp)
                        else:
                            img_path = img_source
                            tmp = None
                        try:
                            img_result = api.upload_image(listing_id, img_path, rank=rank)
                            if not img_result.get("success"):
                                logger.warning(f"Image upload {rank} failed: {img_result.get('error')}")
                        finally:
                            if tmp:
                                try:
                                    tmp.unlink()
                                except Exception:
                                    pass

                if result.get("success"):
                    result["_via"] = "api"
                    self._record_create()
                    return result
                logger.warning(f"API create failed, trying browser: {result.get('error')}")
            except Exception as e:
                logger.warning(f"API create error, trying browser: {e}")

        # Playwright fallback requires images
        if not PLAYWRIGHT_AVAILABLE:
            return {"success": False, "error": "Both API and Playwright failed. Check cookies and install playwright."}

        session = await self._get_session(shop)
        page = await session.navigate(ETSY_CREATE_LISTING)
        await session._dismiss_popups(page)
        await _human_delay(1000, 2000)

        try:
            result = await self._fill_listing_form(
                page, title, description, tags, price, images, quantity,
                who_made, when_made, publish,
            )
            self._record_create()
            return result
        except Exception as e:
            ss_path = SCREENSHOTS_DIR / f"create_error_{int(time.time())}.png"
            SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
            try:
                await page.screenshot(path=str(ss_path))
            except Exception:
                pass
            return {"success": False, "error": str(e), "screenshot": str(ss_path)}

    async def _fill_listing_form(
        self, page, title, description, tags, price, images, quantity,
        who_made, when_made, publish,
    ) -> dict:
        """Fill the Etsy listing creation form (Playwright)."""
        # Upload images
        if images:
            file_input = page.locator('input[type="file"]').first
            for img_source in images:
                img_path = img_source
                temp_file = None
                if img_source.startswith(("http://", "https://")):
                    temp_file = await _download_image_to_temp(img_source)
                    img_path = str(temp_file)
                try:
                    await file_input.set_input_files(img_path)
                    await _human_delay(2000, 4000)
                    try:
                        await page.wait_for_selector(
                            '[data-upload-status="complete"], .image-upload-success',
                            timeout=60000,
                        )
                    except Exception:
                        await page.wait_for_timeout(5000)
                finally:
                    if temp_file:
                        try:
                            temp_file.unlink()
                        except Exception:
                            pass
                await _human_delay(500, 1000)

        # Title
        title_input = page.locator('#listing-edit-title, [name="title"], input[aria-label*="Title"]').first
        await title_input.click()
        await title_input.fill("")
        await title_input.type(title, delay=30)
        await _human_delay()

        # Description
        desc_input = page.locator(
            '#listing-edit-description, textarea[name="description"], '
            '[aria-label*="Description"]'
        ).first
        try:
            await desc_input.click()
            await desc_input.fill("")
            await desc_input.type(description, delay=10)
        except Exception:
            desc_div = page.locator('[contenteditable="true"]').first
            await desc_div.click()
            await page.keyboard.press("Control+A")
            await page.keyboard.type(description, delay=10)
        await _human_delay()

        # Price
        price_input = page.locator(
            '#listing-edit-price, input[name="price"], [aria-label*="Price"]'
        ).first
        await price_input.click()
        await price_input.fill("")
        await price_input.type(f"{price:.2f}", delay=50)
        await _human_delay()

        # Tags
        for tag in tags:
            tag_input = page.locator(
                '#listing-edit-tags input, input[name*="tag"], '
                '[aria-label*="Tags"] input'
            ).first
            try:
                await tag_input.click()
                await tag_input.type(tag, delay=30)
                await page.keyboard.press("Enter")
                await _human_delay(300, 600)
            except Exception:
                break
        await _human_delay()

        # Save / Publish
        if publish:
            btn = page.locator('button:has-text("Publish"), [data-action="publish"]').first
            try:
                await btn.click(timeout=5000)
            except Exception:
                save_btn = page.locator('button:has-text("Save"), [data-action="save"]').first
                await save_btn.click(timeout=5000)
        else:
            save_btn = page.locator(
                'button:has-text("Save as draft"), button:has-text("Save"), [data-action="save"]'
            ).first
            await save_btn.click(timeout=5000)

        await page.wait_for_timeout(3000)

        # Extract listing ID from URL
        listing_id = None
        url = page.url
        for pattern in ["/listings/", "/listing/"]:
            if pattern in url:
                parts = url.split(pattern)
                if len(parts) > 1:
                    lid = parts[1].split("/")[0].split("?")[0]
                    if lid.isdigit():
                        listing_id = lid

        return {
            "success": True,
            "listing_id": listing_id,
            "url": f"{ETSY_BASE}/listing/{listing_id}" if listing_id else page.url,
            "status": "active" if publish else "draft",
            "title": title,
            "_via": "browser",
        }

    async def get_listings(self, shop: str, state: str = "active", limit: int = 1000) -> dict:
        """Get listings. API first, Playwright fallback."""
        if HTTPX_AVAILABLE:
            try:
                api = self._get_api(shop)
                result = api.get_listings(state=state, limit=limit)
                if result.get("success"):
                    result["_via"] = "api"
                    return result
            except Exception as e:
                logger.warning(f"API get_listings error, trying browser: {e}")

        if not PLAYWRIGHT_AVAILABLE:
            return {"success": False, "error": "Neither API nor Playwright available"}

        session = await self._get_session(shop)
        url = f"{ETSY_LISTINGS}?filter={state}"
        page = await session.navigate(url)
        await session._dismiss_popups(page)
        await page.wait_for_timeout(3000)

        listings = await page.evaluate(r'''(limit) => {
            const grid = document.querySelector('ul[class*="wt-block-grid"]');
            if (!grid) return [];
            const items = grid.querySelectorAll(':scope > li');
            const results = [];
            for (const li of items) {
                if (results.length >= limit) break;
                const actionDiv = li.querySelector('[id^="listing-actions-"]');
                const listingId = actionDiv ? actionDiv.id.replace('listing-actions-', '') : null;
                if (!listingId) continue;
                let title = '', url = '';
                for (const a of li.querySelectorAll('a[href*="/listing/"]')) {
                    const m = (a.getAttribute('href') || '').match(/\/listing\/\d+\/([^?]+)/);
                    if (m) { title = m[1].replace(/-/g, ' '); url = a.getAttribute('href').split('?')[0]; break; }
                }
                const text = li.innerText?.trim() || '';
                const priceMatch = text.match(/\$[\d,.]+/);
                results.push({ listing_id: listingId, title, url, price: priceMatch ? priceMatch[0] : null });
            }
            return results;
        }''', limit)

        return {"success": True, "shop": shop, "state": state, "count": len(listings), "listings": listings, "_via": "browser"}

    async def get_listing(self, shop: str, listing_id: str) -> dict:
        """Get listing details. API first, Playwright fallback."""
        if HTTPX_AVAILABLE:
            try:
                api = self._get_api(shop)
                result = api.get_listing(listing_id)
                if result.get("success"):
                    result["_via"] = "api"
                    return result
            except Exception as e:
                logger.warning(f"API get_listing error: {e}")

        if not PLAYWRIGHT_AVAILABLE:
            return {"success": False, "error": "Neither API nor Playwright available"}

        session = await self._get_session(shop)
        page = await session.navigate(f"{ETSY_BASE}/your/shops/me/listing-editor/edit/{listing_id}")
        await session._dismiss_popups(page)
        await page.wait_for_timeout(3000)

        form_data = await page.evaluate(r'''() => {
            const get = (sel) => { const el = document.querySelector(sel); return el ? (el.value || el.innerText || null) : null; };
            return {
                title: get('textarea[name="title"]'),
                description: get('textarea[name="description"]'),
                price: get('input[name="variations.configuration.price"]'),
                quantity: get('input[name="quantity"]'),
            };
        }''')

        listing = {"listing_id": listing_id}
        if form_data:
            for key, val in form_data.items():
                if val is not None and val != '':
                    listing[key] = val
        listing["url"] = f"{ETSY_BASE}/listing/{listing_id}"

        return {"success": True, "listing": listing, "_via": "browser"}

    async def update_listing(self, shop: str, listing_id: str, **fields) -> dict:
        """Update listing fields. API first, Playwright fallback."""
        if HTTPX_AVAILABLE:
            try:
                api = self._get_api(shop)
                result = api.update_listing(listing_id, **fields)
                if result.get("success"):
                    result["_via"] = "api"
                    return result
            except Exception as e:
                logger.warning(f"API update error: {e}")

        if not PLAYWRIGHT_AVAILABLE:
            return {"success": False, "error": "Neither API nor Playwright available"}

        session = await self._get_session(shop)
        page = await session.navigate(f"{ETSY_BASE}/your/shops/me/listing-editor/edit/{listing_id}")
        await session._dismiss_popups(page)
        await page.wait_for_timeout(3000)

        try:
            if "title" in fields:
                el = page.locator('textarea[name="title"], [name="title"]').first
                await el.click()
                await el.fill("")
                await el.type(fields["title"][:140], delay=30)
                await _human_delay()
            if "price" in fields:
                el = page.locator('input[name*="price"]').first
                await el.click()
                await el.fill("")
                await el.type(f"{float(fields['price']):.2f}", delay=50)
                await _human_delay()
            if "quantity" in fields:
                el = page.locator('input[name="quantity"]').first
                await el.click()
                await el.fill("")
                await el.type(str(int(fields["quantity"])), delay=50)
                await _human_delay()

            await page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
            await _human_delay(500, 1000)
            save_btn = page.locator('button.wt-btn--primary:has-text("Publish changes")')
            await save_btn.click(timeout=10000)
            await page.wait_for_timeout(3000)

            return {"success": True, "listing_id": listing_id, "updated_fields": list(fields.keys()), "_via": "browser"}
        except Exception as e:
            return {"success": False, "error": str(e), "listing_id": listing_id}

    async def delete_listing(self, shop: str, listing_id: str) -> dict:
        """Delete a listing. API first, Playwright fallback."""
        if HTTPX_AVAILABLE:
            try:
                api = self._get_api(shop)
                result = api.delete_listing(listing_id)
                if result.get("success"):
                    result["_via"] = "api"
                    return result
            except Exception as e:
                logger.warning(f"API delete error: {e}")
        return {"success": False, "error": "API delete failed and no Playwright fallback for delete"}

    async def upload_images(self, shop: str, listing_id: str, image_urls: list[str]) -> dict:
        """Upload images to a listing. API first, Playwright fallback."""
        if HTTPX_AVAILABLE:
            try:
                api = self._get_api(shop)
                uploaded = 0
                for rank, img_source in enumerate(image_urls, 1):
                    tmp = None
                    if img_source.startswith(("http://", "https://")):
                        tmp = await _download_image_to_temp(img_source)
                        img_path = str(tmp)
                    else:
                        img_path = img_source
                    try:
                        result = api.upload_image(listing_id, img_path, rank=rank)
                        if result.get("success"):
                            uploaded += 1
                    finally:
                        if tmp:
                            try:
                                tmp.unlink()
                            except Exception:
                                pass
                return {"success": uploaded > 0, "listing_id": listing_id, "images_uploaded": uploaded, "_via": "api"}
            except Exception as e:
                logger.warning(f"API upload error: {e}")
        return {"success": False, "error": "Image upload failed"}

    async def get_orders(self, shop: str, status: str = "open") -> dict:
        """Get orders (Playwright only - no API endpoint for orders)."""
        if not PLAYWRIGHT_AVAILABLE:
            return {"success": False, "error": "Playwright required for orders"}

        session = await self._get_session(shop)
        url = ETSY_ORDERS + ("/completed" if status == "completed" else "")
        page = await session.navigate(url)
        await session._dismiss_popups(page)
        await page.wait_for_timeout(3000)

        orders = await page.evaluate(r'''() => {
            const body = document.body.innerText || '';
            const results = [];
            const orderRe = /Select this order from (.+?) on (.+?)\n[\s\S]*?#(\d+)\$([\d.]+)[\s\S]*?Ordered (.+?)(?:\n|$)/g;
            let match;
            while ((match = orderRe.exec(body)) !== null) {
                results.push({ buyer: match[1].trim(), completed_date: match[2].trim(), order_id: match[3], total: "$" + match[4], ordered_date: match[5].trim() });
            }
            return results;
        }''')

        return {"success": True, "shop": shop, "status": status, "count": len(orders), "orders": orders}

    async def get_order(self, shop: str, order_id: str) -> dict:
        """Get order details (Playwright only)."""
        if not PLAYWRIGHT_AVAILABLE:
            return {"success": False, "error": "Playwright required for order details"}

        session = await self._get_session(shop)
        page = await session.navigate(f"{ETSY_BASE}/your/orders/sold/{order_id}")
        await session._dismiss_popups(page)
        await page.wait_for_timeout(2000)

        try:
            text = await page.inner_text("body")
            return {"success": True, "order": {"order_id": order_id, "page_text": text[:5000], "url": page.url}}
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def check_sessions(self, use_api: bool = True) -> dict:
        """Check all shop sessions for validity."""
        results = {}
        for alias in SHOPS:
            config = EtsyShopConfig.from_alias(alias)
            if not config.cookie_file.is_file():
                results[alias] = "NO_COOKIES"
                continue

            if use_api and HTTPX_AVAILABLE:
                try:
                    api = EtsyAPI(config)
                    results[alias] = "ACTIVE" if api.is_logged_in() else "EXPIRED"
                    api.close()
                except Exception as e:
                    results[alias] = f"ERROR: {e}"
            elif PLAYWRIGHT_AVAILABLE:
                try:
                    session = EtsySession(config)
                    await session.start()
                    results[alias] = "ACTIVE" if await session.is_logged_in() else "EXPIRED"
                    await session.close()
                except Exception as e:
                    results[alias] = f"ERROR: {e}"
            else:
                results[alias] = "NO_CLIENT"

        return {"success": True, "sessions": results}

    async def close_all(self):
        """Close all active sessions and API clients."""
        for session in self._sessions.values():
            try:
                await session.close()
            except Exception:
                pass
        self._sessions.clear()
        for api in self._api_clients.values():
            try:
                api.close()
            except Exception:
                pass
        self._api_clients.clear()


# =============================================================================
# CONVENIENCE FUNCTIONS
# =============================================================================

_browser: Optional[EtsyBrowser] = None


def _get_browser() -> EtsyBrowser:
    global _browser
    if _browser is None:
        _browser = EtsyBrowser()
    return _browser


def _run(coro):
    """Run an async function, handling existing event loops."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        # Already in async context - create a new loop in a thread
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            return pool.submit(asyncio.run, coro).result()
    else:
        return asyncio.run(coro)


def check_sessions(use_api: bool = True) -> dict:
    """Check all shop sessions."""
    _ensure_config()
    return _run(_get_browser().check_sessions(use_api=use_api))


def get_listing(shop: Optional[str] = None, listing_id: str = "") -> dict:
    """Get listing details (API first, browser fallback)."""
    _ensure_config()
    return _run(_get_browser().get_listing(shop or DEFAULT_SHOP, listing_id))


def get_listings(shop: Optional[str] = None, state: str = "active", limit: int = 1000) -> dict:
    """Get all listings (API first, browser fallback)."""
    _ensure_config()
    return _run(_get_browser().get_listings(shop or DEFAULT_SHOP, state=state, limit=limit))


def create_listing(
    shop: Optional[str] = None,
    title: str = "",
    description: str = "",
    tags: Optional[list[str]] = None,
    price: float = 9.99,
    images: Optional[list[str]] = None,
    quantity: int = 999,
    publish: bool = False,
    taxonomy_id: int = 77,
    is_digital: bool = True,
) -> dict:
    """Create a new listing (API first, browser fallback)."""
    _ensure_config()
    return _run(_get_browser().create_listing(
        shop=shop or DEFAULT_SHOP, title=title, description=description,
        tags=tags or [], price=price, images=images,
        quantity=quantity, publish=publish, taxonomy_id=taxonomy_id,
        is_digital=is_digital,
    ))


def update_listing(shop: Optional[str] = None, listing_id: str = "", **fields) -> dict:
    """Update a listing (API first, browser fallback)."""
    _ensure_config()
    return _run(_get_browser().update_listing(shop or DEFAULT_SHOP, listing_id, **fields))


def delete_listing(shop: Optional[str] = None, listing_id: str = "") -> dict:
    """Delete a listing."""
    _ensure_config()
    return _run(_get_browser().delete_listing(shop or DEFAULT_SHOP, listing_id))


def upload_images(shop: Optional[str] = None, listing_id: str = "", image_urls: Optional[list[str]] = None) -> dict:
    """Upload images to a listing."""
    _ensure_config()
    return _run(_get_browser().upload_images(shop or DEFAULT_SHOP, listing_id, image_urls or []))


def batch_update(shop: Optional[str] = None, listing_ids: Optional[list[str]] = None, **fields) -> dict:
    """Batch update multiple listings via API."""
    _ensure_config()
    if not listing_ids:
        return {"success": False, "error": "No listing_ids provided"}
    config = EtsyShopConfig.from_alias(shop or DEFAULT_SHOP)
    api = EtsyAPI(config)
    try:
        return api.batch_update(listing_ids, **fields)
    finally:
        api.close()


def get_sections(shop: Optional[str] = None) -> dict:
    """Get shop sections via API."""
    _ensure_config()
    config = EtsyShopConfig.from_alias(shop or DEFAULT_SHOP)
    api = EtsyAPI(config)
    try:
        return api.get_sections()
    finally:
        api.close()


def list_shops() -> dict:
    """List configured shops and their cookie status."""
    _ensure_config()
    shops_status = {}
    for alias, name in SHOPS.items():
        cookie_file = COOKIES_DIR / f"etsy-{alias}.json"
        shops_status[alias] = {
            "name": name,
            "cookies": "present" if cookie_file.is_file() else "missing",
            "cookie_file": str(cookie_file),
        }
    return {"success": True, "shops": shops_status, "default": DEFAULT_SHOP}


def _ensure_config():
    """Load config if not already loaded."""
    if not SHOPS:
        load_config()
    if not SHOPS:
        raise RuntimeError(
            "No shops configured. Create a config.toml or use add_shop() to register shops.\n"
            "See: https://github.com/robomello/etsy-browser#setup"
        )


# =============================================================================
# CLI
# =============================================================================


def main():
    """CLI entry point."""
    if len(sys.argv) < 2:
        print("etsy-browser - Manage Etsy shops via internal API + Playwright")
        print()
        print("Usage:")
        print("  etsy-browser check-sessions          Check cookie sessions for all shops")
        print("  etsy-browser import-cookies <alias>   Import cookies from Chrome DevTools")
        print("  etsy-browser list-shops               List configured shops")
        print("  etsy-browser api-test <alias> [id]    Test API access for a shop")
        print("  etsy-browser refresh-cookies          Hit dashboard for all shops (keep-alive)")
        print()
        print("Setup:")
        print("  1. Copy config.example.toml to config.toml")
        print("  2. Add your shop alias and name")
        print("  3. Export cookies from Chrome DevTools")
        print("  4. Run: etsy-browser import-cookies <alias>")
        print()
        if SHOPS:
            print(f"Configured shops: {list(SHOPS.keys())}")
        else:
            print("No shops configured yet. Create a config.toml first.")
        sys.exit(0)

    # Load config for all commands
    try:
        load_config()
    except Exception:
        pass  # Some commands work without config

    cmd = sys.argv[1]

    if cmd == "check-sessions":
        if not SHOPS:
            print("No shops configured. Create a config.toml first.")
            sys.exit(1)
        print("Checking Etsy sessions...\n")
        result = _run(_get_browser().check_sessions())
        for alias, status in result["sessions"].items():
            icon = "+" if status == "ACTIVE" else "-"
            print(f"  {icon} {alias}: {status}")

    elif cmd == "import-cookies":
        if len(sys.argv) < 3:
            print("Usage: etsy-browser import-cookies <alias>")
            sys.exit(1)
        alias = sys.argv[2]

        cookie_file = COOKIES_DIR / f"etsy-{alias}.json"
        COOKIES_DIR.mkdir(parents=True, exist_ok=True)

        shop_name = SHOPS.get(alias, alias)
        print(f"Import cookies for '{alias}' ({shop_name})")
        print(f"Target: {cookie_file}")
        print()
        print("Instructions:")
        print("  1. Log into Etsy in Chrome")
        print("  2. Open DevTools > Application > Cookies > https://www.etsy.com")
        print("  3. Right-click > 'Copy all as JSON' (or use Cookie-Editor extension)")
        print()
        print("Paste the JSON below (Ctrl+D when done):")

        try:
            raw = sys.stdin.read()
            cookies = json.loads(raw)
            if not isinstance(cookies, list):
                print("Error: Expected a JSON array of cookies")
                sys.exit(1)

            with open(cookie_file, "w") as f:
                json.dump(cookies, f, indent=2)

            print(f"\nSaved {len(cookies)} cookies to {cookie_file}")
            loaded = _load_cookies(cookie_file)
            print(f"Normalized {len(loaded)} cookies (ready for injection)")

            # Auto-register shop if not in config
            if alias not in SHOPS:
                print(f"\nNote: '{alias}' is not in config.toml. Add it or use add_shop() at runtime.")

        except json.JSONDecodeError as e:
            print(f"Error: Invalid JSON: {e}")
            sys.exit(1)

    elif cmd == "list-shops":
        if not SHOPS:
            print("No shops configured. Create a config.toml first.")
            sys.exit(1)
        result = list_shops()
        for alias, info in result["shops"].items():
            icon = "+" if info["cookies"] == "present" else "-"
            print(f"  {icon} {alias}: {info['name']} ({info['cookies']})")
        print(f"\nDefault shop: {result['default']}")

    elif cmd == "api-test":
        if len(sys.argv) < 3:
            print("Usage: etsy-browser api-test <alias> [listing_id]")
            sys.exit(1)
        alias = sys.argv[2]
        listing_id = sys.argv[3] if len(sys.argv) > 3 else ""

        if alias not in SHOPS:
            print(f"Unknown shop '{alias}'. Configured: {list(SHOPS.keys())}")
            sys.exit(1)

        print(f"Testing API access for {alias}...\n")
        config = EtsyShopConfig.from_alias(alias)
        api = EtsyAPI(config)
        try:
            logged_in = api.is_logged_in()
            print(f"  Logged in: {logged_in}")
            if not logged_in:
                print("  Cookies expired. Re-export from Chrome DevTools.")
                return

            csrf, shop_id = api._fetch_csrf_and_shop_id()
            print(f"  Shop ID: {shop_id}")
            print(f"  CSRF nonce: {csrf[:40]}...")

            if listing_id:
                print(f"\n  Fetching listing {listing_id}...")
                result = api.get_listing(listing_id)
                if result.get("success"):
                    listing = result["listing"]
                    print(f"  Title: {listing.get('title', '')[:80]}")
                    print(f"  Price: ${listing.get('price', 0):.2f}")
                    print(f"  Quantity: {listing.get('quantity')}")
                    print(f"  Tags: {len(listing.get('tags', []))} tags")
                    print(f"  Images: {len(listing.get('images', []))} images")
                else:
                    print(f"  Error: {result.get('error')}")
        finally:
            api.close()

    elif cmd == "refresh-cookies":
        if not SHOPS:
            print("No shops configured.")
            sys.exit(1)
        print("Refreshing cookies (hitting dashboard)...\n")
        for alias in SHOPS:
            cookie_file = COOKIES_DIR / f"etsy-{alias}.json"
            if not cookie_file.is_file():
                print(f"  - {alias}: NO_COOKIES")
                continue
            config = EtsyShopConfig.from_alias(alias)
            api = EtsyAPI(config)
            try:
                start = time.time()
                logged_in = api.is_logged_in()
                ms = int((time.time() - start) * 1000)
                status = "ACTIVE" if logged_in else "EXPIRED"
                icon = "+" if logged_in else "-"
                print(f"  {icon} {alias}: {status} ({ms}ms)")
            except Exception as e:
                print(f"  - {alias}: ERROR ({e})")
            finally:
                api.close()

    else:
        print(f"Unknown command: {cmd}")
        print("Run 'etsy-browser' without arguments for help.")
        sys.exit(1)


if __name__ == "__main__":
    main()
