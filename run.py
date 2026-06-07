#!/usr/bin/env python3
"""easyapply-worker — standalone CLI.

Run the LinkedIn / Pracuj.pl auto-apply worker from a local config.yaml, with no
SaaS, no Postgres, and no Redis.

    python run.py list
    python run.py linkedin --search "Backend Developer"
    python run.py pracuj   --search 0 --max 10 --headed

See README.md for setup and the config.yaml schema.
"""

from __future__ import annotations

# Load .env BEFORE importing app modules (LLM_* / settings read environment).
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

import argparse
import asyncio
import logging
import os
import signal
import sys
import uuid

# Print UTF-8 regardless of console codepage — Pracuj job titles contain Polish
# characters (ł, ż, ę…) that crash a legacy cp1252 Windows console otherwise.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from app import db, queue
from app.local_config import load_config, ConfigError


def _setup_logging(verbose: bool):
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # The worker logs a lot at INFO; keep it readable when -v is on.


def _install_sigint():
    state = {"n": 0}

    def _handler(sig, frame):
        state["n"] += 1
        queue.request_cancel()
        if state["n"] >= 2:
            raise KeyboardInterrupt
        print("\n[!] Cancelling after the current job finishes... (Ctrl-C again to force quit)")

    try:
        signal.signal(signal.SIGINT, _handler)
    except Exception:
        pass


def _new_run_id(platform: str) -> str:
    return f"{platform}-{uuid.uuid4().hex[:8]}"


def _resolve_max(args, search: dict, cfg) -> int:
    if args.max is not None:
        return int(args.max)
    if search.get("max_applications"):
        return int(search["max_applications"])
    return int(cfg.settings.get("max_applications", 25))


# ─── LinkedIn ─────────────────────────────────────────────────────────

async def _run_linkedin(cfg, search, max_apps):
    from app.apply import run_automation  # lazy: pulls in playwright

    user_id = cfg.user_id
    run_id = _new_run_id("linkedin")
    counts = {"applied": 0, "skipped": 0, "failed": 0}

    db.set_run_context(
        user_id=user_id, run_id=run_id, platform="linkedin", filter_id="local-filter",
        profile=cfg.profile, search=search, credentials=cfg.credentials,
        proxy=cfg.proxy, daily_limit=cfg.daily_limit, max_applications=max_apps,
    )

    async def on_progress(applied, skipped, failed):
        counts.update(applied=applied, skipped=skipped, failed=failed)
        await db.update_run_progress(run_id, applied, skipped, failed)
        await queue.update_progress(run_id, "RUNNING", applied=applied, skipped=skipped, failed=failed)

    async def is_cancelled():
        return await queue.is_cancelled(run_id)

    await db.update_run_status(run_id, "RUNNING")
    try:
        await run_automation(run_id, user_id, "local-filter", on_progress, is_cancelled, max_apps)
        await db.complete_run(run_id, "COMPLETED", counts["applied"], counts["skipped"], counts["failed"])
    except Exception as e:
        await db.complete_run(run_id, "FAILED", counts["applied"], counts["skipped"], counts["failed"], str(e)[:500])
        print(f"\n[error] {e}")


# ─── Pracuj.pl ────────────────────────────────────────────────────────

async def _run_pracuj(cfg, search, max_apps):
    from app.pracuj_cli_runner import run_pracuj  # lazy: pulls in camoufox

    user_id = cfg.user_id
    run_id = _new_run_id("pracuj")

    db.set_run_context(
        user_id=user_id, run_id=run_id, platform="pracuj", filter_id="local-filter",
        profile=cfg.profile, search=search, credentials=cfg.credentials,
        proxy=cfg.proxy, daily_limit=cfg.daily_limit, max_applications=max_apps,
    )

    run_data = {
        "run_id": run_id, "user_id": user_id, "platform": "pracuj", "filter_id": "local-filter",
        "keywords": search.get("keywords", []),
        "location": search.get("location", ""),
        "radius_km": search.get("radius_km"),
        "work_mode": search.get("work_mode"),
        "contract_type": search.get("contract_type"),
        "experience_level": search.get("experience_level"),
        "work_schedule": search.get("work_schedule"),
        "quick_apply_only": bool(search.get("quick_apply_only", False)),
        "max_applications": max_apps,
        "daily_limit": cfg.daily_limit,
        "strictness": search.get("strictness", "balanced"),
    }
    await run_pracuj(run_data)


# ─── Dispatch ─────────────────────────────────────────────────────────

def _cmd_list(cfg):
    if not cfg.searches:
        print("No searches defined in config.yaml.")
        return
    print(f"Searches in {cfg.path}:\n")
    for i, s in enumerate(cfg.searches):
        plat = (s.get("platform") or "?").lower()
        kws = s.get("keywords")
        kws = ", ".join(kws) if isinstance(kws, list) else (kws or "")
        loc = s.get("location", "")
        print(f"  [{i}] {s.get('name', '(unnamed)')}  —  {plat}  |  {kws}  |  {loc}")


def _run(platform: str, args):
    cfg = load_config(args.config)

    if args.headed:
        os.environ["HEADLESS"] = "false"
        from app.config import settings
        settings.headless = False

    search = cfg.find_search(args.search, platform=platform)
    sp = (search.get("platform") or "").lower()
    if sp and sp != platform:
        print(f"[error] search '{search.get('name')}' is platform '{sp}', not '{platform}'.")
        sys.exit(2)

    max_apps = _resolve_max(args, search, cfg)
    _install_sigint()

    print(f"▶ {platform} run — search: {search.get('name')!r}  (max {max_apps})\n")
    fn = _run_linkedin if platform == "linkedin" else _run_pracuj
    try:
        asyncio.run(fn(cfg, search, max_apps))
    except KeyboardInterrupt:
        print("\n[!] Aborted.")
        sys.exit(130)


def main():
    parser = argparse.ArgumentParser(
        prog="easyapply",
        description="Standalone LinkedIn / Pracuj.pl auto-apply worker.",
    )
    parser.add_argument("-c", "--config", help="Path to config.yaml (default: ./config.yaml or $EASYAPPLY_CONFIG)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose worker logs")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List the searches defined in config.yaml")

    for name in ("linkedin", "pracuj"):
        p = sub.add_parser(name, help=f"Run a {name} search")
        p.add_argument("-s", "--search", required=True, help="Search name or index (see `list`)")
        p.add_argument("-m", "--max", type=int, help="Max applications this run (overrides config)")
        p.add_argument("--headed", action="store_true", help="Show the browser window (default: headless)")

    args = parser.parse_args()
    _setup_logging(getattr(args, "verbose", False))

    try:
        if args.command == "list":
            _cmd_list(load_config(args.config))
        else:
            _run(args.command, args)
    except ConfigError as e:
        print(f"[config error] {e}")
        sys.exit(2)


if __name__ == "__main__":
    main()
