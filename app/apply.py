"""
Apply orchestrator — ties search + form engine + AI together.

This is the main entry point called by the worker loop in main.py.
For each run, it:
1. Loads user profile + filter config
2. Launches browser, ensures login
3. For each search term:
   a. Navigate to search URL
   b. Parse job listings
   c. For each job: check dedup → check blacklist → open Easy Apply → fill forms → submit
   d. Paginate through results
4. Reports progress to Redis + DB after each application
5. Handles cancellation, daily limits, and errors gracefully
"""
import os
import time

import logging
import asyncio
import hashlib
from typing import Callable, Awaitable, Optional
from datetime import datetime, timezone

from app.browser import BrowserEngine
from app.linkedin_auth import ensure_logged_in
from app.form_engine import ResumeUploadError
from app.search import (
    SearchConfig, load_search_config, build_search_url, resolve_geo_id,
    parse_job_listings, click_job_card, get_job_description, PageCrashedError,
    has_easy_apply_button, click_easy_apply, go_to_next_page,
    check_daily_limit,
    extract_years_of_experience, check_blacklist, normalize_work_style,
)
from app.form_engine import navigate_and_fill, submit_application, discard_application, scrape_filled_answers
from app.ai_answerer import score_job_relevance
from app import db
from app.config import settings


class DailyLimitError(RuntimeError):
    """Raised when LinkedIn's daily Easy Apply limit is detected."""
    pass

logger = logging.getLogger("worker.apply")


async def run_automation(
    run_id: str,
    user_id: str,
    filter_id: str,
    on_progress: Callable[[int, int, int], Awaitable[None]],
    is_cancelled: Callable[[], Awaitable[bool]],
    max_applications: int | None = None,
):
    """
    Main automation entry point called by the worker loop.

    Args:
        run_id: UUID of the current JobRun
        user_id: UUID of the user
        filter_id: UUID of the job filter to use
        on_progress: Callback(applied, skipped, failed) to report progress
        is_cancelled: Callback() → bool to check if run was cancelled
    """
    browser = None
    applied = 0
    skipped = 0
    failed = 0
    consecutive_no_button = 0  # Track consecutive "no Easy Apply button" failures
    NO_BUTTON_ABORT_THRESHOLD = 5  # Abort after N in a row — likely daily limit

    try:
        # ─── Load user data ──────────────────────────
        profile = await db.get_user_profile(user_id)
        if not profile:
            raise RuntimeError(f"No profile found for user {user_id}")

        # ─── Check plan daily limit ──────────────────
        plan_limit = await db.get_user_plan_limit(user_id)
        today_count = await db.get_today_applied_count(user_id, platform='linkedin')
        remaining = max(0, plan_limit - today_count)
        logger.info(f"Plan limit: {plan_limit}/day | Used today: {today_count} | Remaining: {remaining}")
        if remaining == 0:
            raise RuntimeError(f"Daily application limit reached ({today_count}/{plan_limit}). Upgrade your plan for more.")

        # Proxy country = where the user is physically based (NOT where they're job-hunting)
        proxy_country = profile.get("country", "")
        if not proxy_country:
            raise RuntimeError(
                "Country not set. Go to Settings → Country you're based in "
                "and select your country. We need this to connect from the right "
                "location and keep your LinkedIn account safe."
            )
        proxy_config = await db.get_user_proxy_config(user_id)
        browser = BrowserEngine(user_id, proxy_country=proxy_country, proxy_config=proxy_config)

        job_filter = await db.get_job_filter(filter_id)
        if not job_filter:
            raise RuntimeError(f"No job filter found: {filter_id}")

        config = load_search_config(job_filter)
        if not config.search_terms:
            raise RuntimeError("No search terms configured in job filter")

        # AI relevance threshold — trial users skip relevance matching entirely
        is_trial = await db.is_trial_user(user_id)
        if is_trial:
            relevance_threshold = 0
            logger.info("Trial mode — AI relevance matching disabled, applying to all Easy Apply jobs")
        else:
            confidence_raw = profile.get("confidence_level", "2") or "2"
            try:
                confidence_int = int(confidence_raw)
            except (ValueError, TypeError):
                confidence_int = 2
            relevance_threshold = {1: 3, 2: 4, 3: 5}.get(confidence_int, 4)
            logger.info(f"AI relevance threshold: {relevance_threshold}/10 (strictness {confidence_int}/3)")

        # Override filter's max with run-level max if provided (run slider is already plan-capped)
        if max_applications is not None:
            config.max_applications = max_applications
            logger.info(f"Run max_applications: {config.max_applications}")

        # Determine resume from filter's linked Resume record
        resume_path = job_filter.get("resume_path")
        resume_label = job_filter.get("resume_label") or job_filter.get("resume_filename")
        resume_id = job_filter.get("resume_id")
        resume_needs_sync = job_filter.get("resume_needs_sync", True)
        if resume_path:
            # DB stores paths like "uploads/resumes/userId/file.pdf"
            # Docker mount: ./uploads → /data/resumes (RESUMES_DIR)
            # Strip the "uploads/" prefix to avoid double path
            if resume_path.startswith("uploads/"):
                resume_path = resume_path[len("uploads/"):]
            resume_path = f"{settings.resumes_dir}/{resume_path}"
            if os.path.exists(resume_path):
                logger.info(f"Resume for this filter: {resume_label} → {resume_path} (needsSync={resume_needs_sync})")
            else:
                logger.error(f"Resume file NOT FOUND: {resume_path}")
                resume_path = None
        resume_selected = False  # Track if we've already selected resume this run
        _last_heartbeat = time.monotonic()  # Heartbeat throttle tracker

        # ─── Launch browser ──────────────────────────
        await browser.launch()

        # ─── Login ───────────────────────────────────
        try:
            logged_in = await ensure_logged_in(browser, user_id, run_id=run_id)
        except RuntimeError:
            raise  # Proxy errors etc. — already have user-friendly message
        if not logged_in:
            raise RuntimeError("Failed to login to LinkedIn — please check your LinkedIn credentials are correct and your account isn't locked.")

        # ─── Resolve location to geoId ────────────────
        if config.location and not config.geo_id:
            geo_id = await resolve_geo_id(browser, config.location)
            if geo_id:
                config.geo_id = geo_id
            else:
                logger.warning(f"Could not resolve geoId for '{config.location}' — search will not be location-filtered")

        # ─── Process each search term ────────────────
        for term in config.search_terms:
            if await is_cancelled():
                logger.info("Run cancelled — stopping")
                break

            search_url = build_search_url(term, config)
            logger.info(f'Searching: "{term}" → {search_url}')

            # Clear LinkedIn's cached search state before navigating
            # LinkedIn's React SPA caches location/filters in localStorage/sessionStorage
            # which overrides URL parameters. Clear it to force URL params to apply.
            try:
                await browser.page.evaluate("""
                    () => {
                        // Clear all search-related storage
                        try {
                            // Remove all sessionStorage (search filters are stored here)
                            sessionStorage.clear();
                            // Remove search-related localStorage keys
                            const keysToRemove = [];
                            for (let i = 0; i < localStorage.length; i++) {
                                const key = localStorage.key(i);
                                if (key && (key.includes('search') || key.includes('job') ||
                                    key.includes('filter') || key.includes('voyager') ||
                                    key.includes('geo') || key.includes('location'))) {
                                    keysToRemove.push(key);
                                }
                            }
                            keysToRemove.forEach(k => localStorage.removeItem(k));
                        } catch(e) {}
                    }
                """)
            except Exception:
                pass

            # Navigate with retry — don't crash the whole run on a single timeout
            nav_ok = False
            for attempt in range(1, 4):
                try:
                    await browser.page.goto(search_url, wait_until="domcontentloaded", timeout=45000)
                    nav_ok = True
                    break
                except Exception as nav_err:
                    logger.warning(f"Navigation attempt {attempt}/3 failed: {nav_err}")
                    if attempt < 3:
                        await asyncio.sleep(5)
            if not nav_ok:
                logger.error(f"Skipping search term '{term}' after 3 failed navigation attempts")
                continue

            await browser.human_delay(2.0, 4.0)
            logger.info(f"Landed on: {browser.page.url}")

            # Filters are baked into the URL — no DOM interaction needed

            # ─── Paginate through results ────────────
            for page_num in range(1, settings.max_search_pages + 1):
                if await is_cancelled():
                    break

                # Check daily limit
                if await check_daily_limit(browser):
                    logger.warning("Daily limit reached — ending run")
                    raise DailyLimitError("LinkedIn daily Easy Apply limit reached")

                # Parse job listings
                jobs = await parse_job_listings(browser)
                if not jobs:
                    logger.info(f"No jobs found on page {page_num}")
                    break

                logger.info(f"Page {page_num}: {len(jobs)} jobs to process")
                # Log first 5 jobs' extracted data for debugging
                for i, j in enumerate(jobs[:5]):
                    logger.info(f"  Job[{i}]: title='{j.title}' company='{j.company}' location='{j.location}' work_style='{j.work_style}' id={j.job_id}")

                # ─── Process each job ────────────────
                for job in jobs:
                    if await is_cancelled():
                        break

                    # ─── Heartbeat (every ~60s) ──────
                    if time.monotonic() - _last_heartbeat >= 60:
                        await db.heartbeat(run_id)
                        _last_heartbeat = time.monotonic()

                    if applied >= config.max_applications:
                        logger.info(f"Reached max applications ({config.max_applications})")
                        return

                    # Check plan daily limit (including previous runs today)
                    if today_count + applied >= plan_limit:
                        logger.info(f"Plan daily limit reached ({today_count + applied}/{plan_limit})")
                        return

                    # Dedup check
                    if await db.is_already_applied(run_id, job.job_id):
                        logger.info(f"Already applied: {job.title} | {job.company}")
                        skipped += 1
                        await on_progress(applied, skipped, failed)
                        continue

                    # Work-style guard — skip jobs whose work style doesn't match filter
                    if config.work_styles and job.work_style:
                        allowed = {normalize_work_style(s) for s in config.work_styles}
                        actual = normalize_work_style(job.work_style)
                        if actual and actual not in allowed:
                            logger.info(f"Skipping {job.title}: work style mismatch — {job.work_style} (filter: {', '.join(config.work_styles)})")
                            await db.create_application(
                                run_id=run_id, linkedin_job_id=job.job_id,
                                job_title=job.title, company=job.company,
                                job_url=job.job_url, location=job.location,
                                status="SKIPPED", work_style=job.work_style,
                                failure_reason=f"work style mismatch: {job.work_style}",
                            )
                            skipped += 1
                            await on_progress(applied, skipped, failed)
                            continue

                    # Click into job details
                    try:
                        clicked = await click_job_card(browser, job)
                    except PageCrashedError:
                        # Browser page crashed — abort remaining jobs on this page
                        remaining = len(jobs) - jobs.index(job)
                        logger.error(f"Page crashed — skipping {remaining} remaining jobs on this page")
                        skipped += remaining
                        await on_progress(applied, skipped, failed)
                        break  # Exit job loop, try next search term / page
                    if not clicked:
                        logger.info(f"Skipping {job.title}: couldn't click job card")
                        await db.create_application(
                            run_id=run_id, linkedin_job_id=job.job_id,
                            job_title=job.title, company=job.company,
                            job_url=job.job_url, location=job.location,
                            status="SKIPPED", work_style=job.work_style,
                            failure_reason="couldn't click job card",
                        )
                        skipped += 1
                        await on_progress(applied, skipped, failed)
                        continue

                    # Get description for blacklist & experience check
                    description = await get_job_description(browser)

                    # Fallback: grab title from detail page if card extraction missed it
                    if not job.title:
                        try:
                            title_el = browser.page.locator(".job-details-jobs-unified-top-card__job-title, .jobs-unified-top-card__job-title, h1.t-24")
                            fallback_title = await title_el.first.text_content(timeout=3000)
                            if fallback_title:
                                job.title = fallback_title.strip()
                                logger.info(f"Title fallback from detail page: {job.title}")
                        except Exception:
                            pass

                    # Blacklist check
                    should_skip, reason = check_blacklist(description, job.company, config)
                    if should_skip:
                        logger.info(f"Skipping {job.title}: {reason}")
                        await db.create_application(
                            run_id=run_id, linkedin_job_id=job.job_id,
                            job_title=job.title, company=job.company,
                            job_url=job.job_url, location=job.location,
                            status="SKIPPED", work_style=job.work_style,
                            failure_reason=reason,
                        )
                        skipped += 1
                        await on_progress(applied, skipped, failed)
                        continue

                    # Experience check
                    if config.max_experience > 0 and description:
                        exp_required = extract_years_of_experience(description)
                        if exp_required > config.max_experience:
                            skip_reason = f"requires {exp_required} years (max {config.max_experience})"
                            logger.info(f"Skipping {job.title}: {skip_reason}")
                            await db.create_application(
                                run_id=run_id, linkedin_job_id=job.job_id,
                                job_title=job.title, company=job.company,
                                job_url=job.job_url, location=job.location,
                                status="SKIPPED", work_style=job.work_style,
                                failure_reason=skip_reason,
                            )
                            skipped += 1
                            await on_progress(applied, skipped, failed)
                            continue

                    # AI relevance check (skipped for trial users)
                    if not is_trial and description:
                        score = await score_job_relevance(
                            profile, description,
                            job_title=job.title, company=job.company,
                            search_keywords=config.search_terms,
                        )
                        if score < relevance_threshold:
                            logger.info(f"Skipping {job.title}: low relevance ({score}/10, threshold {relevance_threshold}/10)")
                            await db.create_application(
                                run_id=run_id, linkedin_job_id=job.job_id,
                                job_title=job.title, company=job.company,
                                job_url=job.job_url, location=job.location,
                                status="SKIPPED", work_style=job.work_style,
                                failure_reason=f"low relevance ({score}/10, threshold {relevance_threshold}/10)",
                            )
                            skipped += 1
                            await on_progress(applied, skipped, failed)
                            continue

                    # Check if already applied on LinkedIn (shows "Applied X ago" or disabled button)
                    try:
                        applied_badge = browser.page.locator(', '.join([
                            ".jobs-apply-button--top-card[disabled]",
                            ".jobs-apply-button[aria-disabled='true']",
                            ".artdeco-inline-feedback:has-text('Applied')",
                            "span:has-text('Applied'):near(.jobs-apply-button)",
                            # Polish
                            ".artdeco-inline-feedback:has-text('Zaaplikowano')",
                            "span:has-text('Zaaplikowano'):near(.jobs-apply-button)",
                            # Spanish
                            ".artdeco-inline-feedback:has-text('Solicitud enviada')",
                            # French
                            ".artdeco-inline-feedback:has-text('Candidature envoyée')",
                            # German
                            ".artdeco-inline-feedback:has-text('Beworben')",
                            # Dutch
                            ".artdeco-inline-feedback:has-text('Gesolliciteerd')",
                            # Italian
                            ".artdeco-inline-feedback:has-text('Candidatura inviata')",
                        ]))
                        if await applied_badge.count() > 0:
                            logger.info(f"Skipping {job.title}: already applied on LinkedIn")
                            await db.create_application(
                                run_id=run_id, linkedin_job_id=job.job_id,
                                job_title=job.title, company=job.company,
                                job_url=job.job_url, location=job.location,
                                status="SKIPPED", work_style=job.work_style,
                                failure_reason="already applied on LinkedIn",
                            )
                            skipped += 1
                            await on_progress(applied, skipped, failed)
                            continue
                    except Exception:
                        pass

                    # Check for Easy Apply button
                    if not await has_easy_apply_button(browser):
                        consecutive_no_button += 1
                        logger.info(f"Skipping {job.title}: no Easy Apply button ({consecutive_no_button}/{NO_BUTTON_ABORT_THRESHOLD} consecutive)")

                        # After N consecutive failures, check if LinkedIn daily limit hit
                        if consecutive_no_button >= NO_BUTTON_ABORT_THRESHOLD:
                            if await check_daily_limit(browser):
                                logger.error("LinkedIn daily Easy Apply limit reached — aborting run")
                                raise DailyLimitError("LinkedIn daily Easy Apply limit reached")
                            else:
                                logger.error(f"{NO_BUTTON_ABORT_THRESHOLD} consecutive jobs had no Easy Apply button — aborting run (likely daily limit)")
                                raise DailyLimitError("LinkedIn daily Easy Apply limit reached (all buttons disabled)")

                        await db.create_application(
                            run_id=run_id, linkedin_job_id=job.job_id,
                            job_title=job.title, company=job.company,
                            job_url=job.job_url, location=job.location,
                            status="SKIPPED", work_style=job.work_style,
                            failure_reason="no Easy Apply button",
                        )
                        skipped += 1
                        await on_progress(applied, skipped, failed)
                        continue

                    # ─── Tailor resume if enabled ────────────
                    effective_resume_path = resume_path
                    effective_resume_label = resume_label
                    effective_resume_needs_sync = resume_needs_sync
                    resume_text = profile.get("resume_text", "")
                    if job_filter.get("tailor_resume") and description and resume_text:
                        try:
                            from app.resume_tailor import tailor_for_job
                            photo_path = profile.get("resume_photo_path")
                            if photo_path:
                                # Resolve to filesystem path (same pattern as resume_path)
                                if photo_path.startswith("uploads/"):
                                    photo_path = photo_path[len("uploads/"):]
                                photo_path = f"{settings.resumes_dir}/{photo_path}"
                                if not os.path.exists(photo_path):
                                    photo_path = None

                            effective_resume_path = await tailor_for_job(
                                resume_text=resume_text,
                                description=description,
                                job_title=job.title,
                                profile=profile,
                                job_id=job.job_id,
                                photo_path=photo_path,
                            )
                            # Check tailored PDF isn't over LinkedIn's 2MB limit
                            tailored_size = os.path.getsize(effective_resume_path) if os.path.exists(effective_resume_path) else 0
                            if tailored_size > 2 * 1024 * 1024:
                                logger.warning(f"⚠ Tailored resume {tailored_size/1024/1024:.1f}MB exceeds 2MB — using original")
                                effective_resume_path = resume_path
                                effective_resume_label = resume_label
                                effective_resume_needs_sync = resume_needs_sync
                            else:
                                candidate_name = profile.get("name", "Resume").strip()
                                effective_resume_label = f"{candidate_name} - Resume"
                                effective_resume_needs_sync = True  # Always upload fresh tailored PDF
                                logger.info(f"📄 Tailored resume generated for: {job.title} ({tailored_size/1024:.0f}KB)")
                        except Exception as e:
                            logger.warning(f"Resume tailoring failed, using original: {e}")
                            effective_resume_path = resume_path
                            effective_resume_label = resume_label
                            effective_resume_needs_sync = resume_needs_sync

                    # ─── Apply to job ────────────────
                    try:
                        fail_reason = await _apply_to_job(
                            browser, user_id, profile, job,
                            description, effective_resume_path, effective_resume_label,
                            resume_selected, run_id,
                            resume_id=resume_id,
                            resume_needs_sync=effective_resume_needs_sync,
                        )
                        if fail_reason is None:
                            if not resume_selected and resume_id:
                                # First successful application — resume was used, safe to clear needsSync
                                logger.info(f"First application succeeded — clearing needsSync for resume {resume_id}")
                                await db.clear_resume_sync_flag(resume_id)
                            resume_selected = True  # LinkedIn remembers selection
                            applied += 1
                            consecutive_no_button = 0  # Reset on success
                            logger.info(f"✓ Applied: {job.title} | {job.company}")
                        else:
                            failed += 1
                            # Track consecutive "no Easy Apply button" from click_easy_apply
                            if "no Easy Apply button" in (fail_reason or ""):
                                consecutive_no_button += 1
                                if consecutive_no_button >= NO_BUTTON_ABORT_THRESHOLD:
                                    logger.error(f"LinkedIn daily Easy Apply limit reached — {consecutive_no_button} consecutive button failures")
                                    raise DailyLimitError("LinkedIn daily Easy Apply limit reached (all buttons disabled)")
                            else:
                                consecutive_no_button = 0  # Different failure, reset
                            logger.warning(f"✗ Failed: {job.title} | {job.company} — {fail_reason}")
                            await db.create_application(
                                run_id=run_id, linkedin_job_id=job.job_id,
                                job_title=job.title, company=job.company,
                                job_url=job.job_url, location=job.location,
                                status="FAILED", work_style=job.work_style,
                                failure_reason=fail_reason,
                            )

                    except DailyLimitError:
                        raise

                    except ResumeUploadError as e:
                        # Resume upload failed — stop the entire run
                        logger.error(f"Resume upload failed, stopping run: {e}")
                        await discard_application(browser)
                        raise RuntimeError(str(e))

                    except Exception as e:
                        logger.error(f"Error applying to {job.title}: {e}")
                        failed += 1
                        await discard_application(browser)
                        await db.create_application(
                            run_id=run_id, linkedin_job_id=job.job_id,
                            job_title=job.title, company=job.company,
                            job_url=job.job_url, location=job.location,
                            status="FAILED", work_style=job.work_style,
                            failure_reason=str(e)[:200],
                        )

                    await on_progress(applied, skipped, failed)

                    # Cooldown between applications
                    await browser.human_delay(2.0, 5.0)

                # ─── Break if limits reached during this page ────────────────
                if applied >= config.max_applications:
                    logger.info(f"Reached max applications ({config.max_applications}) on page {page_num}")
                    break

                if today_count + applied >= plan_limit:
                    logger.info(f"Plan daily limit reached ({today_count + applied}/{plan_limit}) on page {page_num}")
                    break

                # Try next page
                if not await go_to_next_page(browser, search_url, page_num):
                    break
                await browser.human_delay(2.0, 4.0)

            # ─── Break search term loop if limits reached ────────────────
            if applied >= config.max_applications or today_count + applied >= plan_limit:
                break

    except Exception as e:
        logger.error(f"Automation error: {e}")
        raise
    finally:
        await browser.close()
        logger.info(f"Run complete: {applied} applied, {skipped} skipped, {failed} failed")


async def _apply_to_job(
    browser: BrowserEngine,
    user_id: str,
    profile: dict,
    job,
    description: str,
    resume_path: Optional[str],
    resume_label: Optional[str],
    resume_already_selected: bool,
    run_id: str,
    resume_id: Optional[str] = None,
    resume_needs_sync: bool = True,
) -> str | None:
    """
    Apply to a single job via Easy Apply.
    Returns None on success, or a user-friendly failure reason string.
    """
    # Open Easy Apply modal
    if not await click_easy_apply(browser):
        return "no Easy Apply button"

    # Navigate and fill all form steps
    ready, collected_answers = await navigate_and_fill(
        browser, user_id, profile,
        work_location=job.location,
        job_description=description,
        resume_path=resume_path if not resume_already_selected else None,
        resume_label=resume_label if not resume_already_selected else None,
        resume_needs_sync=resume_needs_sync if not resume_already_selected else False,
        resume_id=resume_id,
    )

    if not ready:
        logger.warning(f"Failed to complete form for: {job.title}")
        await discard_application(browser)
        return "Application had too many pages to complete"

    # Use answers collected during form filling (more reliable than scraping review page)
    import json
    answers_json = json.dumps(collected_answers, ensure_ascii=False) if collected_answers else None

    # Submit
    submitted = await submit_application(browser)

    if submitted:
        # Record in DB
        await db.create_application(
            run_id=run_id,
            linkedin_job_id=job.job_id,
            job_title=job.title,
            company=job.company,
            job_url=job.job_url,
            location=job.location,
            status="APPLIED",
            work_style=job.work_style,
            answers_json=answers_json,
        )
        return None

    await discard_application(browser)
    return "Could not find Submit button"
