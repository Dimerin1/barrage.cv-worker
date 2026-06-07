"""Local single-user config loader (standalone edition).

Replaces the SaaS database as the source of "who is applying and what are they
searching for". Everything the worker needs about the user — profile, resume,
LinkedIn / Pracuj credentials, optional proxy, and the list of saved searches —
lives in one `config.yaml` file. See `config.example.yaml` for the full schema.
"""

from __future__ import annotations

import os
import yaml
from typing import Any, Optional


class ConfigError(RuntimeError):
    pass


class LocalConfig:
    def __init__(self, data: dict, path: str):
        self.path = path
        self.raw = data or {}
        self.user_id: str = str(self.raw.get("user_id") or "local-user")
        self.profile: dict = self.raw.get("profile") or {}
        self.credentials: dict = self.raw.get("credentials") or {}
        self.proxy: Optional[dict] = self.raw.get("proxy") or None
        self.settings: dict = self.raw.get("settings") or {}
        self.searches: list[dict] = self.raw.get("searches") or []

        if not self.profile.get("email"):
            raise ConfigError("config.yaml: profile.email is required")

    # ─── Lookups ──────────────────────────────────────
    def list_searches(self) -> list[dict]:
        return self.searches

    def find_search(self, name_or_index: str, platform: Optional[str] = None) -> dict:
        """Find a saved search by its `name`, or by 0-based index (as a string)."""
        candidates = self.searches
        if platform:
            candidates = [s for s in self.searches if (s.get("platform") or "").lower() == platform.lower()]

        # Index match
        if name_or_index is not None and str(name_or_index).isdigit():
            idx = int(name_or_index)
            if 0 <= idx < len(candidates):
                return candidates[idx]
            raise ConfigError(f"Search index {idx} out of range (have {len(candidates)})")

        # Exact name, then case-insensitive substring
        for s in candidates:
            if (s.get("name") or "") == name_or_index:
                return s
        low = (name_or_index or "").lower()
        matches = [s for s in candidates if low and low in (s.get("name") or "").lower()]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(repr(s.get("name")) for s in matches)
            raise ConfigError(f"Ambiguous search '{name_or_index}' — matches: {names}")
        raise ConfigError(f"No search named '{name_or_index}' found in config.yaml")

    @property
    def daily_limit(self) -> int:
        return int(self.settings.get("daily_limit", 50))


_loaded: Optional[LocalConfig] = None


def load_config(path: Optional[str] = None) -> LocalConfig:
    """Load (and cache) the YAML config. CONFIG path resolution order:
    explicit arg → $EASYAPPLY_CONFIG → ./config.yaml
    """
    global _loaded
    if _loaded is not None and path is None:
        return _loaded
    cfg_path = path or os.environ.get("EASYAPPLY_CONFIG") or os.path.join(os.getcwd(), "config.yaml")
    if not os.path.exists(cfg_path):
        raise ConfigError(
            f"Config file not found: {cfg_path}\n"
            "Copy config.example.yaml to config.yaml and fill it in."
        )
    with open(cfg_path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    _loaded = LocalConfig(data, cfg_path)
    return _loaded


def get_config() -> LocalConfig:
    if _loaded is None:
        return load_config()
    return _loaded
