"""Worker configuration (standalone edition).

Loaded from a local .env file + environment variables via pydantic-settings.
This is the SAME `settings` object the automation modules expect — only the
defaults changed (local data dirs instead of Docker paths, proxy off by default).

The SaaS version of this project read per-user data from Postgres + a Redis queue.
The standalone edition replaces that with a local `config.yaml` (see
`app/local_config.py`) and a local SQLite history (see `app/db.py`). This file only
holds machine-level settings (where to store browser profiles, headless on/off, etc.).
"""

import os
import tempfile
from pydantic_settings import BaseSettings


def _data_dir() -> str:
    """Root folder for browser profiles / sessions / local history."""
    d = os.environ.get("EASYAPPLY_DATA_DIR") or os.path.join(os.getcwd(), ".easyapply")
    os.makedirs(d, exist_ok=True)
    return d


_DATA = _data_dir()


def screenshots_dir() -> str:
    """Cross-platform scratch dir for debug screenshots / temp uploads."""
    d = os.environ.get("SCREENSHOT_DIR") or os.path.join(tempfile.gettempdir(), "easyapply_screenshots")
    os.makedirs(d, exist_ok=True)
    return d


class Settings(BaseSettings):
    """Machine settings loaded from environment / .env."""

    # ─── Browser ──────────────────────────────────────
    headless: bool = True
    browser_profiles_dir: str = os.path.join(_DATA, "profiles")
    resumes_dir: str = os.path.join(_DATA, "resumes")
    pracuj_session_dir: str = os.path.join(_DATA, "profiles", "pracuj_sessions")

    # ─── Proxy (optional) ─────────────────────────────
    # OFF by default — standalone users connect directly unless they configure a
    # proxy in config.yaml. (The SaaS used IPRoyal residential/ISP proxies.)
    proxy_host: str = ""
    proxy_port: int = 0
    proxy_username: str = ""
    proxy_password: str = ""
    proxy_enabled: bool = False
    iproyal_api_token: str = ""

    # ─── CAPTCHA solving (2Captcha) — optional ────────
    # Needed only for sites that throw CAPTCHAs / Cloudflare Turnstile. Leave blank
    # to skip; the worker will simply fail those forms instead of solving them.
    twocaptcha_api_key: str = ""

    # ─── Encryption ───────────────────────────────────
    # Empty = credentials in config.yaml are treated as plaintext (see app/crypto.py).
    credentials_encryption_key: str = ""

    # ─── Timing (human-like delays) ───────────────────
    min_delay_seconds: float = 1.5
    max_delay_seconds: float = 4.0
    click_gap_seconds: float = 0.8
    page_load_timeout: int = 30

    # ─── Limits ───────────────────────────────────────
    max_applications_per_run: int = 50
    max_search_pages: int = 10

    # Legacy fields kept so imports referencing them never break (unused standalone)
    database_url: str = ""
    redis_url: str = ""
    worker_api_key: str = ""
    nextjs_api_url: str = ""
    openrouter_api_key: str = ""

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }


settings = Settings()
