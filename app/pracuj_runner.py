"""
Pracuj.pl run lifecycle orchestrator — search, apply loop, counters, completion.

Ties together pracuj_search and pracuj_apply into a complete autonomous run.
Mirrors the structure of apply.py (LinkedIn run_automation).
"""

from __future__ import annotations

import asyncio
import logging
import traceback

from app.pracuj_search import search_pracuj, PracujJobListing
from app.pracuj_apply import apply_to_job
from app.pracuj_auth import ensure_logged_in, PracujAuthError
from app.browser import BrowserEngine
from app import db
from app.queue import update_progress

logger = logging.getLogger(__name__)

# Plan limits per tier — matches billing tiers in PROJECT.md
DEFAULT_DAILY_LIMIT = 50


async def run_pracuj_automation(run_data: dict) -> None:
    """Main Pracuj.pl run orchestrator.

    Executes: pre-flight checks -> browser init -> auth -> search -> apply loop
    with cancellation checking, daily limit enforcement, counter updates,
    and Redis progress reporting.
    """
    # ── Extract run params ──────────────────────────────────────────────
    run_id = run_data.get("run_id", "")
    user_id = run_data.get("user_id", "")
    filter_id = run_data.get("filter_id", "")
    keywords = run_data.get("keywords", "")
    location = run_data.get("location", "")
    radius_km = run_data.get("radius_km")
    work_mode = run_data.get("work_mode")
    contract_type = run_data.get("contract_type")
    experience_level = run_data.get("experience_level")
    max_applications = run_data.get("max_applications", DEFAULT_DAILY_LIMIT)
    strictness = run_data.get("strictness", "balanced")
    resume_text = run_data.get("resume_text", "")
    user_profile = run_data.get("user_profile", {})
    plan_limit = run_data.get("daily_limit", DEFAULT_DAILY_LIMIT)

    logger.info(
        "Run %s starting: platform=pracuj, keywords=%s, location=%s, max=%d",
        run_id, keywords, location, max_applications,
    )

    browser: BrowserEngine | None = None
    applied_count = 0
    skipped_count = 0
    failed_count = 0

    try:
        # ── Pre-flight: daily limit check ───────────────────────────────
        daily_count = await db.get_daily_application_count_by_platform(user_id, "pracuj")
        if daily_count >= plan_limit:
            logger.info("Run %s: daily limit already reached (%d/%d)", run_id, daily_count, plan_limit)
            await db.complete_run(run_id, "COMPLETED", 0, 0, 0)
            await update_progress(run_id, "COMPLETED", 0, 0, 0, "Daily limit reached")
            return

        remaining = min(max_applications, plan_limit - daily_count)
        logger.info("Run %s: daily count=%d, plan_limit=%d, remaining=%d", run_id, daily_count, plan_limit, remaining)

        # ── Initialize browser ──────────────────────────────────────────
        # Fetch user proxy config (dedicated ISP for paid users, shared residential for trial)
        proxy_config = await db.get_user_proxy_config(user_id)
        browser = BrowserEngine(user_id=user_id, proxy_country="pl", proxy_config=proxy_config)
        await browser.launch()

        # Override Accept-Language to Polish for Pracuj.pl (browser defaults to en-US for LinkedIn)
        await browser.page.context.set_extra_http_headers({
            "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.5"
        })

        # Disable resource blocking for Pracuj — Cloudflare detects missing images/fonts as bot signal
        await browser.page.unroute("**/*")

        # ── Authenticate ────────────────────────────────────────────────
        try:
            await ensure_logged_in(browser, user_id, run_id)
        except PracujAuthError as e:
            logger.error("Run %s: auth failed — %s", run_id, e)
            await db.complete_run(run_id, "FAILED", 0, 0, 0)
            await update_progress(run_id, "FAILED", 0, 0, 0, "Authentication failed")
            return

        # ── Search phase ────────────────────────────────────────────────
        await db.update_run_status(run_id, "SEARCHING", 0, 0, 0)
        await update_progress(run_id, "SEARCHING", 0, 0, 0, "Searching...")

        search_config = {
            "keyword": keywords,
            "location": location,
            "radius_km": radius_km,
            "work_mode": work_mode,
            "contract_type": contract_type,
            "experience_level": experience_level,
            "max_applications": remaining,
            "run_id": run_id,
            "quickApplyOnly": run_data.get("quickApplyOnly", True),
        }

        jobs = await search_pracuj(browser, user_id, search_config)

        if not jobs:
            logger.info("Run %s: no matching jobs found", run_id)
            await db.complete_run(run_id, "COMPLETED", 0, 0, 0)
            await update_progress(run_id, "COMPLETED", 0, 0, 0, "No jobs found")
            return

        total_jobs = len(jobs)
        logger.info("Run %s: found %d jobs to process", run_id, total_jobs)

        # ── Apply loop ──────────────────────────────────────────────────
        await db.update_run_status(run_id, "RUNNING", 0, 0, 0)

        # Convert keywords to list for relevance scoring
        keywords_list = [k.strip() for k in keywords.split(",") if k.strip()] if isinstance(keywords, str) else keywords

        job_index = 0
        while job_index < len(jobs):
            job = jobs[job_index]
            job_index += 1

            # Check cancellation
            cancelled = await db.check_run_cancelled(run_id)
            if cancelled:
                logger.info("Run %s: cancelled by user after %d jobs", run_id, job_index - 1)
                await db.complete_run(run_id, "CANCELLED", applied_count, skipped_count, failed_count)
                await update_progress(
                    run_id, "CANCELLED", applied_count, skipped_count, failed_count,
                    "Cancelled by user")
                return

            # Re-check daily limit (may have changed due to bonus applies)
            current_daily = await db.get_daily_application_count_by_platform(user_id, "pracuj")
            if current_daily >= plan_limit:
                logger.info("Run %s: daily limit reached mid-run (%d/%d)", run_id, current_daily, plan_limit)
                break

            # Check max_applications
            if applied_count >= remaining:
                logger.info("Run %s: max applications reached (%d)", run_id, applied_count)
                break

            # Apply to job
            result = await apply_to_job(
                browser, job, user_id, run_id,
                keywords_list, resume_text, strictness, user_profile,
            )

            # Update counters
            status = result.get("status", "failed")
            if status == "applied":
                applied_count += 1
            elif status == "skipped":
                skipped_count += 1
            else:
                failed_count += 1

            # Update DB counters
            await db.update_run_counters(run_id, applied_count, skipped_count, failed_count)

            # Publish progress to Redis
            await update_progress(
                run_id, "RUNNING", applied_count, skipped_count, failed_count,
                job.title, total_jobs,
            )

            logger.info(
                "Job %d/%d: '%s' at %s -> %s",
                job_index, total_jobs, job.title, job.company, status,
            )

            # Handle multi-apply bonus offers (D-02)
            bonus_ids = result.get("bonus_offer_ids", [])
            if bonus_ids and current_daily + applied_count < plan_limit:
                for bonus_id in bonus_ids:
                    # Create lightweight listing for bonus offer
                    bonus_job = PracujJobListing(
                        offer_id=bonus_id,
                        title=f"Bonus offer {bonus_id}",
                        company="",
                        location="",
                        work_mode="",
                        contract_type="",
                        experience_level="",
                        posted_date="",
                        job_url=f"https://www.pracuj.pl/praca/oferta,{bonus_id}",
                        has_quick_apply=True,
                    )
                    # Append to job list so they get processed in order
                    if bonus_job not in jobs:
                        jobs.append(bonus_job)
                        logger.info("Added bonus offer %s to job queue", bonus_id)

        # ── Completion ──────────────────────────────────────────────────
        await db.complete_run(run_id, "COMPLETED", applied_count, skipped_count, failed_count)
        await update_progress(
            run_id, "COMPLETED", applied_count, skipped_count, failed_count,
            "Run complete")
        logger.info(
            "Run %s completed: %d applied, %d skipped, %d failed",
            run_id, applied_count, skipped_count, failed_count,
        )

    except Exception as e:
        logger.error("Run %s failed with unhandled error: %s", run_id, e)
        logger.debug(traceback.format_exc())
        try:
            await db.complete_run(run_id, "FAILED", applied_count, skipped_count, failed_count)
            await update_progress(
                run_id, "FAILED", applied_count, skipped_count, failed_count,
                f"Error: {str(e)[:100]}")
        except Exception:
            logger.error("Failed to record run failure in DB/Redis")

    finally:
        # Always clean up browser
        if browser:
            try:
                await browser.close()
            except Exception:
                logger.debug("Error closing browser", exc_info=True)
