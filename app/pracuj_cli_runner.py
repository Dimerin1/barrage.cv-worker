"""Pracuj.pl run orchestrator (standalone edition).

Adapted from the SaaS bare-metal Camoufox worker. Same search → apply →
smart-filter-degradation loop, but driven directly by a `run_data` dict built by
the CLI instead of popped off a Redis queue, with progress printed to the console
and cancellation handled via Ctrl-C (app.queue) instead of Redis flags.

The actual automation (pracuj_search / pracuj_apply / pracuj_form_filler / vision
pipeline) is reused unchanged.
"""

from __future__ import annotations

import asyncio
import logging

from app import db
from app import queue
from app.camoufox_browser import CamoufoxBrowser

logger = logging.getLogger("pracuj_worker")

# ─── Pracuj filter value maps (label → numeric id used in search URLs) ──

PRACUJ_CONTRACT_TYPE_MAP = {
    "o_prace": "0", "umowa o pracę": "0",
    "o_dzielo": "1", "umowa o dzieło": "1",
    "zlecenie": "2", "umowa zlecenie": "2",
    "b2b": "3", "kontrakt b2b": "3",
    "na_zastepstwo": "4", "umowa na zastępstwo": "4",
    "agencyjna": "5", "umowa agencyjna": "5",
    "tymczasowa": "6", "umowa o pracę tymczasową": "6",
    "staz": "7", "umowa o staż / praktyki": "7",
}
PRACUJ_EXPERIENCE_LEVEL_MAP = {
    "praktykant": "1", "stażysta": "1",
    "asystent": "3",
    "junior": "17", "młodszy specjalista": "17",
    "mid": "4", "regular": "4", "specjalista": "4",
    "senior": "18", "starszy specjalista": "18",
    "ekspert": "19",
    "kierownik": "5", "koordynator": "5",
    "menedzer": "20", "menedżer": "20",
    "dyrektor": "6",
    "prezes": "21",
    "pracownik fizyczny": "2",
}


def _map_pracuj_values(raw, mapping):
    """Convert comma-separated filter values from labels to numeric IDs if needed."""
    if not raw:
        return raw
    parts = [v.strip() for v in raw.split(",") if v.strip()]
    mapped = []
    for p in parts:
        if p.isdigit():
            mapped.append(p)
        else:
            mapped.append(mapping.get(p.lower(), p))
    return ",".join(mapped) if mapped else None


async def update_progress(run_id, status, applied=0, skipped=0, failed=0, current_job=None, error=None):
    await queue.update_progress(run_id, status, applied=applied, skipped=skipped,
                                failed=failed, current_job=current_job, error=error)


# ─── Search + apply loop (per filter-set) ─────────────────────────────

async def _search_keywords(
    *, browser, run_id, user_id, keywords_list, location, radius_km, work_mode,
    contract_type, experience_level, work_schedule, work_mode_filters,
    quick_apply_only, seen_offer_ids, applied_count, skipped_count, failed_count,
    remaining, plan_limit, max_pages_per_keyword, apply_to_job, PracujJobListing,
    resume_text, strictness, user_profile, resume_label, resume_path,
    resume_needs_sync, resume_id,
):
    """Run the search+apply loop for all keywords with the given filter params.

    Returns (any_jobs_found, applied_count, skipped_count, failed_count, hit_limit).
    """
    any_jobs_found = False
    hit_limit = False

    from app.pracuj_search import build_search_url, parse_job_listings

    for keyword in keywords_list:
        if hit_limit:
            break

        logger.info("Run %s: searching keyword %r", run_id, keyword)

        for page_num in range(1, max_pages_per_keyword + 1):
            if applied_count >= remaining:
                logger.info("Run %s: max applications reached (%d)", run_id, applied_count)
                hit_limit = True
                break

            if await queue.is_cancelled(run_id):
                logger.info("Run %s: cancelled by user", run_id)
                await db.complete_run(run_id, "CANCELLED", applied_count, skipped_count, failed_count)
                await update_progress(run_id, "CANCELLED", applied_count, skipped_count, failed_count, "Cancelled by user")
                return (any_jobs_found, applied_count, skipped_count, failed_count, True)

            logger.info(
                "Search: keyword=%r location=%r page=%d radius=%r wm=%r ct=%r el=%r ws=%r",
                keyword, location, page_num, radius_km, work_mode,
                contract_type, experience_level, work_schedule,
            )
            url = build_search_url(
                keyword=keyword, location=location, radius_km=radius_km, page=page_num,
                work_mode=work_mode, contract_type=contract_type,
                experience_level=experience_level, work_schedule=work_schedule,
            )

            page = browser.page
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(1)

            jobs = await parse_job_listings(page)
            if quick_apply_only:
                quick_apply_jobs = [j for j in jobs if j.has_quick_apply and j.offer_id not in seen_offer_ids]
            else:
                quick_apply_jobs = [j for j in jobs if j.offer_id not in seen_offer_ids]

            if work_mode_filters and quick_apply_jobs:
                before = len(quick_apply_jobs)

                def _job_matches_work_mode(job_wm, allowed):
                    job_modes = set()
                    for part in job_wm.lower().replace("praca ", "").split(","):
                        part = part.strip()
                        if part:
                            job_modes.add(part)
                    return bool(job_modes) and job_modes.issubset(allowed)

                quick_apply_jobs = [j for j in quick_apply_jobs if _job_matches_work_mode(j.work_mode, work_mode_filters)]
                if before != len(quick_apply_jobs):
                    logger.info("Work mode filter: %d -> %d jobs (filter: %s)",
                                before, len(quick_apply_jobs), work_mode_filters)

            logger.info("Keyword %r page %d: %d listings, %d new quick-apply",
                        keyword, page_num, len(jobs), len(quick_apply_jobs))

            if not jobs:
                break  # No more pages for this keyword
            if not quick_apply_jobs:
                continue  # All dupes or no quick-apply, try next page

            any_jobs_found = True

            for job in quick_apply_jobs:
                if applied_count >= remaining:
                    hit_limit = True
                    break

                current_daily = await db.get_daily_application_count_by_platform(user_id, "pracuj")
                if current_daily >= plan_limit:
                    logger.info("Run %s: daily limit hit mid-run", run_id)
                    hit_limit = True
                    break

                seen_offer_ids.add(job.offer_id)
                await update_progress(run_id, "RUNNING", applied_count, skipped_count, failed_count, job.title)

                result = await apply_to_job(
                    browser, job, user_id, run_id,
                    keywords_list, resume_text, strictness, user_profile,
                    resume_label=resume_label, resume_path=resume_path,
                    resume_needs_sync=resume_needs_sync, resume_id=resume_id,
                )

                status = result.get("status", "failed")
                reason = result.get("reason", "")
                if status == "applied":
                    applied_count += 1
                elif status == "skipped":
                    skipped_count += 1
                    if reason == "already_applied":
                        try:
                            await db.record_application_pracuj(
                                run_id=run_id, job_url=job.job_url, job_title=job.title,
                                company=job.company, status="SKIPPED",
                                pracuj_offer_id=job.offer_id,
                                failure_reason="already applied on Pracuj",
                            )
                        except Exception:
                            pass
                else:
                    failed_count += 1

                await db.update_run_counters(run_id, applied_count, skipped_count, failed_count)
                logger.info("Job: '%s' at '%s' -> %s (applied=%d skipped=%d failed=%d)",
                            job.title, job.company, status, applied_count, skipped_count, failed_count)

    return (any_jobs_found, applied_count, skipped_count, failed_count, hit_limit)


# ─── Full run (login → search → degrade → complete) ───────────────────

async def _run_with_camoufox(browser, run_data):
    from app.pracuj_search import PracujJobListing
    from app.pracuj_apply import apply_to_job
    from app.pracuj_auth import ensure_logged_in, PracujAuthError

    run_id = run_data.get("run_id", "")
    user_id = run_data.get("user_id", "")
    keywords = run_data.get("keywords", "")
    location = run_data.get("location", "")
    if isinstance(location, list):
        location = ", ".join(location)

    radius_km = run_data.get("radiusKm") or run_data.get("radius_km")
    work_mode = run_data.get("workMode") or run_data.get("work_mode")
    contract_type = run_data.get("contractType") or run_data.get("contract_type")
    experience_level = run_data.get("experienceLevel") or run_data.get("experience_level")
    work_schedule = run_data.get("workSchedule") or run_data.get("work_schedule")
    if isinstance(work_schedule, list):
        work_schedule = ",".join(str(v) for v in work_schedule) if work_schedule else None

    work_mode_filters = set()
    if isinstance(work_mode, list):
        work_mode_filters = {wm.lower() for wm in work_mode}
    elif isinstance(work_mode, str) and work_mode:
        work_mode_filters = {work_mode.lower()}

    if isinstance(contract_type, list):
        contract_type = ",".join(str(v) for v in contract_type) if contract_type else None
    if isinstance(experience_level, list):
        experience_level = ",".join(str(v) for v in experience_level) if experience_level else None
    contract_type = _map_pracuj_values(contract_type, PRACUJ_CONTRACT_TYPE_MAP)
    experience_level = _map_pracuj_values(experience_level, PRACUJ_EXPERIENCE_LEVEL_MAP)
    max_applications = run_data.get("max_applications", 50)
    strictness = run_data.get("strictness", "balanced")

    user_profile = await db.get_user_profile(user_id) or {}
    resume_text = user_profile.get("resume_text", "") or ""

    # Resume (absolute path resolved by the local data layer)
    resume_label = None
    resume_path = None
    resume_needs_sync = True
    resume_id = None
    try:
        job_filter = await db.get_job_filter(run_data.get("filter_id"))
        if job_filter:
            resume_path = job_filter.get("resume_path")  # already absolute / existence-checked
            resume_label = job_filter.get("resume_label") or job_filter.get("resume_filename")
            resume_id = job_filter.get("resume_id")
            resume_needs_sync = job_filter.get("resume_needs_sync", True)
            if resume_path:
                logger.info("Resume: %s -> %s", resume_label, resume_path)
    except Exception as _e:
        logger.warning("Could not load resume: %s", _e)

    daily_count = await db.get_daily_application_count_by_platform(user_id, "pracuj")
    plan_limit = run_data.get("daily_limit", 50)
    if daily_count >= plan_limit:
        logger.info("Run %s: daily limit already reached (%d/%d)", run_id, daily_count, plan_limit)
        await db.complete_run(run_id, "COMPLETED", 0, 0, 0)
        await update_progress(run_id, "COMPLETED", current_job="Daily limit reached")
        return

    remaining = min(max_applications, plan_limit - daily_count)
    logger.info("Run %s: daily_count=%d plan_limit=%d remaining=%d", run_id, daily_count, plan_limit, remaining)

    try:
        await browser.page.set_extra_http_headers({"Accept-Language": "pl-PL,pl;q=0.9,en;q=0.5"})
    except Exception:
        pass

    try:
        await ensure_logged_in(browser, user_id, run_id)
        browser.page.context._pracuj_user_id = user_id
        browser.page.context._pracuj_work_mode = list(work_mode_filters) if work_mode_filters else []
        browser.page.context._pracuj_contract_type = contract_type or ""
        browser.page.context._pracuj_experience_level = experience_level or ""
    except PracujAuthError as e:
        logger.error("Run %s: auth failed -- %s", run_id, e)
        await db.complete_run(run_id, "FAILED", 0, 0, 0)
        await update_progress(run_id, "FAILED", error="Authentication failed")
        return

    await db.update_run_status(run_id, "RUNNING", 0, 0, 0)
    await update_progress(run_id, "RUNNING", current_job="Searching...")

    keywords_list = keywords if isinstance(keywords, list) else [k.strip() for k in keywords.split(",") if k.strip()]

    applied_count = skipped_count = failed_count = 0
    seen_offer_ids = set()
    max_pages_per_keyword = 10
    quick_apply_only = bool(run_data.get("quickApplyOnly", run_data.get("quick_apply_only", False)))
    logger.info("quickApplyOnly=%s", quick_apply_only)

    seen_offer_ids.update(await db.get_applied_offer_ids_pracuj(user_id))

    _base_kwargs = dict(
        browser=browser, run_id=run_id, user_id=user_id, keywords_list=keywords_list,
        location=location, radius_km=radius_km, work_mode=work_mode,
        quick_apply_only=quick_apply_only, seen_offer_ids=seen_offer_ids,
        remaining=remaining, plan_limit=plan_limit, max_pages_per_keyword=max_pages_per_keyword,
        apply_to_job=apply_to_job, PracujJobListing=PracujJobListing, resume_text=resume_text,
        strictness=strictness, user_profile=user_profile, resume_label=resume_label,
        resume_path=resume_path, resume_needs_sync=resume_needs_sync, resume_id=resume_id,
    )

    any_jobs_found, applied_count, skipped_count, failed_count, hit_limit = await _search_keywords(
        contract_type=contract_type, experience_level=experience_level,
        work_schedule=work_schedule, work_mode_filters=work_mode_filters,
        applied_count=applied_count, skipped_count=skipped_count, failed_count=failed_count,
        **_base_kwargs,
    )

    # Smart filter degradation: drop least-important filters and retry if no jobs found.
    # Drop priority: work_schedule -> contract_type -> experience_level -> work_mode.
    # Never drops: keywords, location, radius.
    degraded_filters = []
    if not hit_limit and applied_count < remaining:
        active_ct, active_el, active_ws = contract_type, experience_level, work_schedule
        active_wm_filters = work_mode_filters

        for filter_name in ["work_schedule", "contract_type", "experience_level", "work_mode"]:
            if hit_limit or applied_count >= remaining:
                break
            if filter_name == "work_schedule" and not active_ws:
                continue
            if filter_name == "contract_type" and not active_ct:
                continue
            if filter_name == "experience_level" and not active_el:
                continue
            if filter_name == "work_mode" and not active_wm_filters:
                continue

            if filter_name == "work_schedule":
                active_ws = None
            elif filter_name == "contract_type":
                active_ct = None
            elif filter_name == "experience_level":
                active_el = None
            elif filter_name == "work_mode":
                active_wm_filters = set()

            degraded_filters.append(filter_name)
            logger.info("Smart filter: removed %s (%d applied, %d remaining) -- retrying [%s]",
                        filter_name, applied_count, remaining - applied_count, ", ".join(degraded_filters))
            await update_progress(run_id, "RUNNING", applied_count, skipped_count, failed_count,
                                  f"Retrying without {filter_name} filter...")

            any_jobs_found, applied_count, skipped_count, failed_count, hit_limit = await _search_keywords(
                contract_type=active_ct, experience_level=active_el, work_schedule=active_ws,
                work_mode_filters=active_wm_filters, applied_count=applied_count,
                skipped_count=skipped_count, failed_count=failed_count, **_base_kwargs,
            )

        if degraded_filters:
            logger.info("Smart filter degradation %s: dropped [%s]",
                        "succeeded" if any_jobs_found else "exhausted", ", ".join(degraded_filters))

    if not any_jobs_found and applied_count == 0:
        logger.info("Run %s: no matching jobs found", run_id)
        await db.complete_run(run_id, "COMPLETED", 0, 0, 0)
        await update_progress(run_id, "COMPLETED", current_job="No jobs found")
        return

    await db.complete_run(run_id, "COMPLETED", applied_count, skipped_count, failed_count)
    await update_progress(run_id, "COMPLETED", applied_count, skipped_count, failed_count, "Run complete")
    logger.info("Run %s completed: applied=%d skipped=%d failed=%d degraded_filters=%s",
                run_id, applied_count, skipped_count, failed_count, degraded_filters or "none")


async def run_pracuj(run_data: dict) -> None:
    """Top-level entry: launch Camoufox and execute one Pracuj run."""
    user_id = run_data.get("user_id", "")
    run_id = run_data.get("run_id", "")

    proxy_config = await db.get_user_proxy_config(user_id)
    browser = None
    try:
        browser = CamoufoxBrowser(user_id=user_id, proxy_config=proxy_config)
        await browser.launch()
        await _run_with_camoufox(browser, run_data)
    except Exception as e:
        logger.error("Run %s unhandled error: %s", run_id, e, exc_info=True)
        try:
            await db.complete_run(run_id, "FAILED", 0, 0, 0, str(e)[:500])
            await update_progress(run_id, "FAILED", error=str(e)[:500])
        except Exception:
            pass
    finally:
        if browser:
            try:
                await browser.close()
            except Exception:
                pass
