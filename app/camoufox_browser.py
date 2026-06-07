"""
CamoufoxBrowser — drop-in replacement for BrowserEngine using Camoufox
(Firefox-based anti-detection browser).

Exposes the same interface as app.browser.BrowserEngine so pracuj_runner.py
and pracuj_auth.py work without modification.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
from pathlib import Path
from typing import Optional

from camoufox.async_api import AsyncCamoufox

from app.config import settings, screenshots_dir

logger = logging.getLogger("pracuj_worker.browser")

SCREENSHOT_DIR = screenshots_dir()


class CamoufoxBrowser:
    """
    Camoufox-backed browser with a BrowserEngine-compatible interface.

    Uses AsyncCamoufox as an async context manager, exposing the same
    page/launch/close/human_delay/click_delay/take_screenshot/safe_click/safe_fill
    API that BrowserEngine provides.
    """

    PROFILE_BASE = settings.pracuj_session_dir

    def __init__(self, user_id: str, proxy_config: dict | None = None):
        self.user_id = user_id
        self._proxy_config = proxy_config
        self._page = None
        self._browser = None
        self._context_mgr = None
        # BrowserEngine compatibility attributes
        self.is_residential_proxy: bool = proxy_config is not None
        # Persistent profile dir for this user
        self._profile_dir = os.path.join(self.PROFILE_BASE, user_id)

    @property
    def page(self):
        return self._page

    async def launch(self):
        """Launch Camoufox browser and return the first page."""
        Path(SCREENSHOT_DIR).mkdir(parents=True, exist_ok=True)

        proxy = None
        if self._proxy_config:
            host = self._proxy_config.get("host", "")
            port = self._proxy_config.get("port", "")
            username = self._proxy_config.get("username", "")
            password = self._proxy_config.get("password", "")
            if host and port:
                proxy = {
                    "server": f"http://{host}:{port}",
                    "username": username,
                    "password": password,
                }
                logger.info("Camoufox launching with proxy %s:%s", host, port)
            else:
                logger.warning("Proxy config present but incomplete — launching without proxy")
        else:
            logger.info("Camoufox launching without proxy")

        # Ensure persistent profile directory exists
        Path(self._profile_dir).mkdir(parents=True, exist_ok=True)

        kwargs = {
            "headless": settings.headless,
            "geoip": False,
            "humanize": True,
            "locale": "pl-PL",
            "os": "windows",
            "persistent_context": True,
            "user_data_dir": self._profile_dir,
            "ignore_https_errors": True,
        }
        if proxy:
            kwargs["proxy"] = proxy

        self._context_mgr = AsyncCamoufox(**kwargs)
        self._browser = await self._context_mgr.__aenter__()

        # persistent_context returns a BrowserContext directly — get or create a page
        pages = self._browser.pages if hasattr(self._browser, 'pages') else []
        if pages:
            self._page = pages[0]
        else:
            self._page = await self._browser.new_page()
        logger.info("Using persistent profile at %s", self._profile_dir)
        logger.info("Camoufox browser launched for user %s", self.user_id)
        return self._page

    async def close(self):
        """Close the browser and clean up."""
        if self._context_mgr is not None:
            try:
                await self._context_mgr.__aexit__(None, None, None)
                logger.info("Camoufox browser closed for user %s", self.user_id)
            except Exception as e:
                logger.debug("Error closing Camoufox: %s", e)
            finally:
                self._context_mgr = None
                self._browser = None
                self._page = None

    async def human_delay(self, min_s: float = 0.5, max_s: float = 1.5):
        """Random human-like delay."""
        await asyncio.sleep(random.uniform(min_s, max_s))

    async def click_delay(self):
        """Short pause after a click action."""
        await asyncio.sleep(random.uniform(0.3, 0.8))

    async def take_screenshot(self, name: str = "debug"):
        """Save a screenshot to SCREENSHOT_DIR."""
        if self._page is None:
            return
        Path(SCREENSHOT_DIR).mkdir(parents=True, exist_ok=True)
        path = os.path.join(SCREENSHOT_DIR, f"{name}_{self.user_id}.png")
        try:
            await self._page.screenshot(path=path)
            logger.debug("Screenshot saved: %s", path)
        except Exception as e:
            logger.debug("Screenshot failed: %s", e)

    async def safe_click(self, selector: str, timeout: int = 10000) -> bool:
        """Click selector, return True on success."""
        if self._page is None:
            return False
        try:
            await self._page.click(selector, timeout=timeout)
            return True
        except Exception as e:
            logger.debug("safe_click(%s) failed: %s", selector, e)
            return False

    async def safe_fill(self, selector: str, text: str, timeout: int = 10000) -> bool:
        """Fill input field, return True on success."""
        if self._page is None:
            return False
        try:
            await self._page.fill(selector, text, timeout=timeout)
            return True
        except Exception as e:
            logger.debug("safe_fill(%s) failed: %s", selector, e)
            return False

    async def relaunch_with_new_proxy(self):
        """
        Stub for BrowserEngine compatibility.
        Camoufox doesn't support mid-session proxy rotation;
        caller should close() and re-create the browser.
        """
        logger.warning(
            "relaunch_with_new_proxy() called on CamoufoxBrowser — "
            "not supported; ignoring."
        )
