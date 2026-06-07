"""
Playwright browser engine — persistent context per user.

Ported from open_chrome.py (Selenium → Playwright):
- Per-user browser profiles via persistent context (--user-data-dir equivalent)
- Human-like delays between actions
- Stealth-oriented settings (disable automation flags, real viewport)
- Manual JS stealth patches for anti-detection (no external deps)

Per browser-automation skill:
- Uses Playwright's auto-wait capabilities
- Prefers user-facing locators (text, role, label)
- Avoids arbitrary timeouts
"""

import asyncio
import random
import logging
from pathlib import Path
from typing import Optional

from playwright.async_api import (
    async_playwright,
    Browser,
    BrowserContext,
    Page,
    Playwright,
)
from app.config import settings

logger = logging.getLogger("worker.browser")

# ─── Stealth JS patches ────────────────────────────────────────
# Same patches that playwright-stealth applies, inlined to avoid
# the broken pkg_resources dependency.
STEALTH_JS = """
// 1. Remove navigator.webdriver flag
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });

// 2. Mock chrome.runtime to look like a real Chrome extension env
window.chrome = { runtime: {}, loadTimes: function(){}, csi: function(){} };

// 3. Override permissions query to hide 'denied' notification permission
const originalQuery = window.navigator.permissions.query;
window.navigator.permissions.query = (parameters) =>
  parameters.name === 'notifications'
    ? Promise.resolve({ state: Notification.permission })
    : originalQuery(parameters);

// 4. Fake plugins array (real Chrome has at least 3)
Object.defineProperty(navigator, 'plugins', {
  get: () => [
    { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer' },
    { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai' },
    { name: 'Native Client', filename: 'internal-nacl-plugin' },
  ],
});

// 5. Fake languages
Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });

// 6. Override WebGL vendor/renderer to match real Chrome
const getParameter = WebGLRenderingContext.prototype.getParameter;
WebGLRenderingContext.prototype.getParameter = function(parameter) {
  if (parameter === 37445) return 'Google Inc. (Intel)';
  if (parameter === 37446) return 'ANGLE (Intel, Intel(R) UHD Graphics 630, OpenGL 4.5)';
  return getParameter.call(this, parameter);
};

// 7. Prevent detection via iframe contentWindow
try {
  const iframe = document.createElement('iframe');
  iframe.style.display = 'none';
  document.body.appendChild(iframe);
  const iframeWindow = iframe.contentWindow;
  if (iframeWindow) {
    Object.defineProperty(iframeWindow.navigator, 'webdriver', { get: () => undefined });
  }
  document.body.removeChild(iframe);
} catch(e) {}
"""


# ─── Country → Timezone / Locale mapping ───────────────────
COUNTRY_TIMEZONES = {
    "us": "America/New_York", "gb": "Europe/London", "uk": "Europe/London",
    "de": "Europe/Berlin", "fr": "Europe/Paris", "pl": "Europe/Warsaw",
    "nl": "Europe/Amsterdam", "es": "Europe/Madrid", "it": "Europe/Rome",
    "se": "Europe/Stockholm", "no": "Europe/Oslo", "dk": "Europe/Copenhagen",
    "fi": "Europe/Helsinki", "at": "Europe/Vienna", "ch": "Europe/Zurich",
    "be": "Europe/Brussels", "ie": "Europe/Dublin", "pt": "Europe/Lisbon",
    "cz": "Europe/Prague", "ro": "Europe/Bucharest", "hu": "Europe/Budapest",
    "ca": "America/Toronto", "au": "Australia/Sydney", "in": "Asia/Kolkata",
    "sg": "Asia/Singapore", "jp": "Asia/Tokyo", "br": "America/Sao_Paulo",
    "mx": "America/Mexico_City", "ae": "Asia/Dubai", "il": "Asia/Jerusalem",
}

COUNTRY_LOCALES = {
    "us": "en-US", "gb": "en-GB", "uk": "en-GB", "de": "de-DE",
    "fr": "fr-FR", "pl": "pl-PL", "nl": "nl-NL", "es": "es-ES",
    "it": "it-IT", "se": "sv-SE", "no": "nb-NO", "dk": "da-DK",
    "fi": "fi-FI", "at": "de-AT", "ch": "de-CH", "be": "nl-BE",
    "ie": "en-IE", "pt": "pt-PT", "cz": "cs-CZ", "ro": "ro-RO",
    "hu": "hu-HU", "ca": "en-CA", "au": "en-AU", "in": "en-IN",
    "sg": "en-SG", "jp": "ja-JP", "br": "pt-BR", "mx": "es-MX",
    "ae": "en-AE", "il": "he-IL",
}


class BrowserEngine:
    """Manages a Playwright browser instance with per-user persistent context."""

    def __init__(self, user_id: str, proxy_country: str = "us", proxy_config: dict | None = None):
        self.user_id = user_id
        self.proxy_country = proxy_country.lower() if proxy_country else "us"
        self._user_proxy = proxy_config  # Per-user ISP proxy credentials (paid users)
        self._playwright: Optional[Playwright] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._proxy_rotation = 0  # Rotation counter — appended to session ID on dead proxy

    @property
    def page(self) -> Page:
        """Get the active page, raising if not launched."""
        if self._page is None:
            raise RuntimeError("Browser not launched. Call launch() first.")
        return self._page

    def _build_proxy_config(self) -> Optional[dict]:
        """
        Build proxy config — ISP (dedicated) for paid users,
        residential (sticky session) for trial users.
        """
        # Paid users: dedicated ISP proxy with unlimited bandwidth
        if self._user_proxy and self._user_proxy.get("host"):
            proxy = {
                "server": f"http://{self._user_proxy['host']}:{self._user_proxy['port']}",
                "username": self._user_proxy["username"],
                "password": self._user_proxy["password"],
            }
            logger.info(
                f"ISP proxy configured: {self._user_proxy['host']}:{self._user_proxy['port']} "
                f"(dedicated, unlimited BW)"
            )
            return proxy

        # Trial users: residential proxy with unique sticky session (7 days)
        if not settings.proxy_enabled or not settings.proxy_username:
            return None

        # IPRoyal password format: basePassword_country-XX_session-SESSIONID_lifetime-168h
        # Session ID includes rotation suffix so a dead IP can be rotated out
        session_id = self.user_id
        if self._proxy_rotation > 0:
            session_id = f"{self.user_id}-r{self._proxy_rotation}"

        proxy_password = (
            f"{settings.proxy_password}"
            f"_country-{self.proxy_country}"
            f"_session-{session_id}"
            f"_lifetime-168h"
        )

        proxy = {
            "server": f"http://{settings.proxy_host}:{settings.proxy_port}",
            "username": settings.proxy_username,
            "password": proxy_password,
        }
        rotation_label = f" rotation={self._proxy_rotation}" if self._proxy_rotation else ""
        logger.info(
            f"Residential proxy configured: {settings.proxy_host}:{settings.proxy_port} "
            f"country={self.proxy_country} session={session_id[:12]}... (sticky 7d){rotation_label}"
        )
        return proxy

    async def launch(self) -> Page:
        """
        Launch browser with persistent context for this user.
        Returns the active page.
        """
        self._playwright = await async_playwright().start()

        # Per-user profile directory (like --user-data-dir in Chrome)
        profile_dir = Path(settings.browser_profiles_dir) / self.user_id
        profile_dir.mkdir(parents=True, exist_ok=True)

        logger.info(f"Launching browser for user {self.user_id} (profile: {profile_dir})")

        # Randomize viewport slightly to avoid fingerprint consistency
        vw = random.randint(1280, 1440)
        vh = random.randint(720, 900)

        # Build proxy config (per-user sticky IP via IPRoyal)
        proxy_config = self._build_proxy_config()

        # Dynamic timezone based on proxy country, but always English locale
        # so LinkedIn serves English UI (all our selectors depend on English text)
        tz = COUNTRY_TIMEZONES.get(self.proxy_country, "America/New_York")
        locale = "en-US"
        lang = "en"

        # Build launch kwargs
        launch_kwargs = dict(
            user_data_dir=str(profile_dir),
            headless=settings.headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-infobars",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-dev-shm-usage",
                "--disable-gpu",
                f"--lang={locale}",
                "--disable-features=IsolateOrigins,site-per-process",
            ],
            ignore_default_args=["--enable-automation"],
            viewport={"width": vw, "height": vh},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/136.0.0.0 Safari/537.36"
            ),
            permissions=["geolocation"],
            locale=locale,
            timezone_id=tz,
        )

        # Add proxy if configured
        if proxy_config:
            launch_kwargs["proxy"] = proxy_config

        # Launch persistent context — preserves cookies/sessions across runs
        self._context = await self._playwright.chromium.launch_persistent_context(
            **launch_kwargs
        )

        # Use existing page or create new one
        if self._context.pages:
            self._page = self._context.pages[0]
        else:
            self._page = await self._context.new_page()

        # Force English Accept-Language header so LinkedIn serves English UI
        await self._context.set_extra_http_headers({"Accept-Language": "en-US,en;q=0.9"})

        # Apply stealth JS patches to hide automation markers
        await self._context.add_init_script(STEALTH_JS)

        # Block images/media/fonts to reduce proxy bandwidth (~60% savings)
        BLOCKED_TYPES = {"image", "media", "font"}
        await self._page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in BLOCKED_TYPES
            else route.continue_(),
        )
        logger.info("Resource blocking enabled (images, media, fonts)")

        # Set default timeout (Playwright auto-waits, but cap it)
        self._page.set_default_timeout(settings.page_load_timeout * 1000)

        proxy_label = f"proxy={self.proxy_country}" if proxy_config else "no-proxy"
        logger.info(f"Browser launched ({vw}x{vh}, {proxy_label}, tz={tz}, stealth patched)")
        return self._page

    async def close(self):
        """Close the browser gracefully."""
        try:
            if self._context:
                await self._context.close()
            if self._playwright:
                await self._playwright.stop()
        except Exception as e:
            logger.warning(f"Error closing browser: {e}")
        finally:
            self._page = None
            self._context = None
            self._playwright = None
            logger.info("Browser closed")

    @property
    def is_residential_proxy(self) -> bool:
        """True if using shared residential proxy (trial users)."""
        return not (self._user_proxy and self._user_proxy.get("host"))

    async def relaunch_with_new_proxy(self) -> Page:
        """
        Close browser and relaunch with a rotated proxy session.
        Forces IPRoyal to assign a new residential IP.
        Only works for residential (trial) proxies — ISP proxies are static.
        """
        self._proxy_rotation += 1
        logger.info(f"Rotating proxy session → rotation {self._proxy_rotation} (new IP will be assigned)")
        await self.close()
        await asyncio.sleep(2)  # Brief pause before relaunch
        return await self.launch()

    # ─── Human-like Delays ────────────────────────────

    async def human_delay(self, min_s: Optional[float] = None, max_s: Optional[float] = None):
        """Wait a random human-like interval."""
        lo = min_s or settings.min_delay_seconds
        hi = max_s or settings.max_delay_seconds
        delay = random.uniform(lo, hi)
        await asyncio.sleep(delay)

    async def click_delay(self):
        """Short delay between clicks (typing individual keys, clicking sequence)."""
        await asyncio.sleep(random.uniform(0.3, settings.click_gap_seconds))

    # ─── Safe Action Helpers ──────────────────────────

    async def safe_click(self, selector: str, timeout: int = 10000) -> bool:
        """Click an element if it exists, with auto-wait. Returns True if clicked."""
        try:
            await self.page.click(selector, timeout=timeout)
            await self.click_delay()
            return True
        except Exception:
            return False

    async def safe_fill(self, selector: str, text: str, timeout: int = 10000) -> bool:
        """Fill a form input if it exists. Returns True if filled."""
        try:
            await self.page.fill(selector, text, timeout=timeout)
            await self.click_delay()
            return True
        except Exception:
            return False

    async def safe_type(self, selector: str, text: str, delay: int = 80) -> bool:
        """Type text character by character (more human-like). Returns True if typed."""
        try:
            await self.page.click(selector, timeout=5000)
            await self.page.type(selector, text, delay=delay)
            await self.click_delay()
            return True
        except Exception:
            return False

    async def safe_select(self, selector: str, value: str, timeout: int = 10000) -> bool:
        """Select a dropdown option by value. Returns True if selected."""
        try:
            await self.page.select_option(selector, value=value, timeout=timeout)
            await self.click_delay()
            return True
        except Exception:
            return False

    async def element_exists(self, selector: str, timeout: int = 3000) -> bool:
        """Check if an element exists on the page."""
        try:
            await self.page.wait_for_selector(selector, timeout=timeout)
            return True
        except Exception:
            return False

    async def get_text(self, selector: str, timeout: int = 5000) -> Optional[str]:
        """Get text content of an element."""
        try:
            el = await self.page.wait_for_selector(selector, timeout=timeout)
            if el:
                return await el.text_content()
        except Exception:
            pass
        return None

    async def scroll_into_view(self, selector: str):
        """Scroll element into view smoothly."""
        try:
            await self.page.eval_on_selector(
                selector,
                "el => el.scrollIntoView({ behavior: 'smooth', block: 'center' })"
            )
            await asyncio.sleep(0.5)
        except Exception:
            pass

    async def take_screenshot(self, name: str = "debug") -> Optional[str]:
        """Take a debug screenshot. Returns the file path."""
        try:
            from app.config import screenshots_dir
            path = str(Path(screenshots_dir()) / f"{name}_{self.user_id}.png")
            await self.page.screenshot(path=path, full_page=False)
            logger.info(f"Screenshot saved: {path}")
            return path
        except Exception as e:
            logger.warning(f"Screenshot failed: {e}")
            return None
