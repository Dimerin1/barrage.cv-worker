"""
Pracuj.pl search module — URL builder, listing parser, pagination, dedup.

Mirrors the structure of search.py (LinkedIn search module).
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from urllib.parse import quote

from playwright.async_api import Page

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PRACUJ_SEARCH_BASE = "https://www.pracuj.pl/praca"
OFFER_ID_PATTERN = re.compile(r"oferta,(\d+)")

# Selectors (from live Playwright research)
OFFER_CARD_SELECTOR = '[data-test="default-offer"]'
OFFER_CARD_FALLBACK = 'article'
QUICK_APPLY_TEXT = "Aplikuj szybko"
SUPEROFERTA_TEXT = "Superoferta"


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class PracujJobListing:
    """Single job listing from Pracuj.pl search results."""

    offer_id: str
    title: str
    company: str
    location: str
    work_mode: str
    contract_type: str
    experience_level: str
    posted_date: str
    job_url: str
    salary: str = ""
    has_quick_apply: bool = False
    is_promoted: bool = False


# ---------------------------------------------------------------------------
# URL builder
# ---------------------------------------------------------------------------

def build_search_url(
    keyword: str,
    location: str,
    radius_km: int | None = None,
    page: int = 1,
    work_mode: str | None = None,
    contract_type: str | None = None,
    experience_level: str | None = None,
    work_schedule: str | None = None,
) -> str:
    """Build a Pracuj.pl search URL from filter parameters.

    URL format: https://www.pracuj.pl/praca/{keyword};kw/{location};wp?rd={radius}&pn={page}
    """
    encoded_keyword = quote(keyword, safe="")
    encoded_location = quote(location, safe="")
    url = f"{PRACUJ_SEARCH_BASE}/{encoded_keyword};kw/{encoded_location};wp"

    # Work mode uses path segments, not query params
    # Format: /praca%20zdalna;wm,home-office
    WM_CODE_MAP = {
        "zdalna": ("praca zdalna", "home-office"),
        "hybrydowa": ("praca hybrydowa", "hybrid"),
        "stacjonarna": ("praca stacjonarna", "full-office"),
        "mobilna": ("praca mobilna", "mobile"),
    }
    if work_mode:
        wm_list = work_mode if isinstance(work_mode, list) else [work_mode]
        wm_labels = []
        wm_codes = []
        for wm in wm_list:
            mapped = WM_CODE_MAP.get(wm.lower())
            if mapped:
                wm_labels.append(mapped[0])
                wm_codes.append(mapped[1])
        if wm_codes:
            label_str = quote(",".join(wm_labels), safe="")
            code_str = ",".join(wm_codes)
            url += f"/{label_str};wm,{code_str}"

    params: list[str] = []
    # Remote-only jobs are nationwide — radius is irrelevant
    is_remote_only = (isinstance(work_mode, list) and work_mode == ["zdalna"]) or work_mode == "zdalna"
    if radius_km is not None and not is_remote_only:
        # Snap to Pracuj's valid radius values: 0, 10, 20, 30, 50, 100
        _valid = [0, 10, 20, 30, 50, 100]
        _r = int(radius_km)
        _snapped = min(_valid, key=lambda v: abs(v - _r))
        params.append(f"rd={_snapped}")
    if page > 1:
        params.append(f"pn={page}")
    if contract_type:
        params.append(f"tc={quote(contract_type, safe='')}")
    if experience_level:
        params.append(f"et={quote(experience_level, safe='')}")
    if work_schedule:
        params.append(f"ws={quote(work_schedule, safe='')}")

    if params:
        url += "?" + "&".join(params)

    return url


# ---------------------------------------------------------------------------
# Listing parser
# ---------------------------------------------------------------------------

async def parse_job_listings(page: Page) -> list[PracujJobListing]:
    """Extract all job listings from the current Pracuj.pl search results page.

    Tries data-test selectors first, falls back to article elements.
    """
    cards = await page.query_selector_all(OFFER_CARD_SELECTOR)
    if not cards:
        cards = await page.query_selector_all(OFFER_CARD_FALLBACK)
    if not cards:
        logger.warning("No job listing cards found on page")
        return []

    listings: list[PracujJobListing] = []

    for card in cards:
        try:
            # Title + URL from the heading link
            title_el = await card.query_selector("h2 a")
            if not title_el:
                title_el = await card.query_selector("a[href*='oferta']")
            title = (await title_el.inner_text()).strip() if title_el else ""
            job_url = (await title_el.get_attribute("href")) or "" if title_el else ""

            # Extract offer_id from URL
            offer_id = ""
            match = OFFER_ID_PATTERN.search(job_url)
            if match:
                offer_id = match.group(1)
            if not offer_id:
                logger.debug("Skipping card — no offer_id in URL: %s", job_url)
                continue

            # Company name
            company_el = await card.query_selector("h4 a")
            if not company_el:
                company_el = await card.query_selector("[data-test='text-company-name']")
            company = (await company_el.inner_text()).strip() if company_el else ""

            # Location
            location_el = await card.query_selector("[data-test='text-region']")
            if not location_el:
                # Fallback: look for location-like text after company
                location_el = await card.query_selector("h5")
            location_text = (await location_el.inner_text()).strip() if location_el else ""

            # Work mode, contract type, experience level — extracted from tag/badge elements
            work_mode = ""
            contract_type = ""
            experience_level = ""
            posted_date = ""
            salary = ""

            # Try to get all info tags from the card
            info_els = await card.query_selector_all("[data-test*='offer-additional-info']")
            if not info_els:
                info_els = await card.query_selector_all("li")

            for info_el in info_els:
                text = (await info_el.inner_text()).strip().lower()
                if any(wm in text for wm in ("stacjonarna", "hybrydowa", "zdalna", "mobilna", "remote")):
                    work_mode = text
                elif any(ct in text for ct in ("umowa", "b2b", "kontrakt", "zlecenie")):
                    contract_type = text
                elif any(el in text for el in ("junior", "senior", "mid", "specjalista", "kierownik", "ekspert", "praktykant", "asystent", "menedżer", "dyrektor", "prezes")):
                    experience_level = text

            # Salary
            salary_el = await card.query_selector("[data-test='text-salary']")
            if not salary_el:
                salary_el = await card.query_selector("[class*='salary']")
            if salary_el:
                salary = (await salary_el.inner_text()).strip()

            # Posted date
            date_el = await card.query_selector("[data-test='text-published-date']")
            if date_el:
                posted_date = (await date_el.inner_text()).strip()

            # Quick-apply badge detection
            card_text = await card.inner_text()
            has_quick_apply = QUICK_APPLY_TEXT in card_text
            is_promoted = SUPEROFERTA_TEXT in card_text

            listings.append(PracujJobListing(
                offer_id=offer_id,
                title=title,
                company=company,
                location=location_text,
                work_mode=work_mode,
                contract_type=contract_type,
                experience_level=experience_level,
                posted_date=posted_date,
                job_url=job_url,
                salary=salary,
                has_quick_apply=has_quick_apply,
                is_promoted=is_promoted,
            ))

        except Exception:
            logger.exception("Failed to parse job card")
            continue

    logger.info("Parsed %d listings from page", len(listings))
    return listings


# ---------------------------------------------------------------------------
# Search orchestrator
# ---------------------------------------------------------------------------

# Maximum pages to prevent runaway pagination
MAX_SEARCH_PAGES = 20


async def search_pracuj(
    browser,  # BrowserEngine
    user_id: str,
    config: dict,
) -> list[PracujJobListing]:
    """Full Pracuj.pl search flow: login, paginate, filter quick-apply, dedup.

    config keys:
        keyword, location, radius_km, work_mode, contract_type,
        experience_level, max_applications, run_id
    """
    from app.pracuj_auth import ensure_logged_in
    from app import db

    keyword = config.get("keyword", "")
    location = config.get("location", "")
    radius_km = config.get("radius_km") or config.get("radiusKm")
    work_mode = config.get("work_mode") or config.get("workMode")
    contract_type = config.get("contract_type") or config.get("contractType")
    experience_level = config.get("experience_level") or config.get("experienceLevel")
    run_id = config.get("run_id", "")

    logger.info(
        "Searching Pracuj.pl: %s in %s (radius: %skm)",
        keyword, location, radius_km or "any",
    )

    # Ensure we're logged in before searching
    await ensure_logged_in(browser, user_id, run_id)
    page = browser.page

    all_listings: list[PracujJobListing] = []
    current_page = 1

    while current_page <= MAX_SEARCH_PAGES:
        url = build_search_url(
            keyword=keyword,
            location=location,
            radius_km=radius_km,
            page=current_page,
            work_mode=work_mode,
            contract_type=contract_type,
            experience_level=experience_level,
        )

        await page.goto(url, wait_until="domcontentloaded")
        # Brief wait for dynamic content to render
        await asyncio.sleep(1)

        # On page 1, apply sidebar work-mode filters via Tryb pracy checkboxes.
        # URL params for wm= are stripped by Pracuj; sidebar clicks are the reliable path.
        # Pracuj sidebar structure: checkbox elements with text like "praca zdalna760 ofert"
        if current_page == 1 and work_mode:
            work_mode_list = work_mode if isinstance(work_mode, list) else [work_mode]
            sidebar_label_map = {
                "zdalna": "praca zdalna",
                "hybrydowa": "praca hybrydowa",
                "stacjonarna": "praca stacjonarna",
                "mobilna": "praca mobilna",
            }
            clicked_any = False
            for mode in work_mode_list:
                label_text = sidebar_label_map.get(mode)
                if not label_text:
                    continue
                try:
                    # Pracuj sidebar: checkbox with accessible name like "praca zdalna760 ofert"
                    cb = page.get_by_role("checkbox", name=re.compile(label_text, re.IGNORECASE))
                    found = await cb.count() > 0
                    if not found:
                        # Fallback: click the label/container with the text
                        cb = page.locator(f'text="{label_text}"').first
                        found = await cb.count() > 0
                    if found:
                        await cb.click()
                        await asyncio.sleep(0.5)
                        clicked_any = True
                        logger.info("Clicked sidebar filter: %s", label_text)
                    else:
                        logger.warning("Sidebar checkbox not found: %s", label_text)
                except Exception:
                    logger.exception("Failed to click sidebar filter: %s", label_text)
            if clicked_any:
                try:
                    apply_btn = page.locator('button:has-text("Pokaż oferty")').first
                    if await apply_btn.count() > 0:
                        await apply_btn.click()
                        await page.wait_for_load_state("domcontentloaded")
                        await asyncio.sleep(1.5)
                        logger.info("Applied sidebar work-mode filters via Pokaz oferty")
                    else:
                        logger.warning("Pokaz oferty button not found")
                except Exception:
                    logger.exception("Failed to click Pokaz oferty")

        page_listings = await parse_job_listings(page)

        if not page_listings:
            logger.info("Page %d: no listings found, stopping pagination", current_page)
            break

        quick_apply_count = sum(1 for j in page_listings if j.has_quick_apply)
        logger.info(
            "Page %d: found %d listings (%d quick-apply)",
            current_page, len(page_listings), quick_apply_count,
        )

        all_listings.extend(page_listings)
        current_page += 1

    # Filter: keep only quick-apply listings (SRCH-03)
    quick_apply_only = config.get('quickApplyOnly', True)
    if quick_apply_only:
        quick_apply_listings = [j for j in all_listings if j.has_quick_apply]
        skipped = len(all_listings) - len(quick_apply_listings)
        if skipped:
            logger.info('Skipped %d non-quick-apply jobs', skipped)
    else:
        quick_apply_listings = all_listings
        logger.info('quickApplyOnly=False: keeping all %d listings', len(all_listings))

    # Dedup: remove already-applied offers
    applied_ids = await db.get_applied_offer_ids_pracuj(user_id)
    deduped = [j for j in quick_apply_listings if j.offer_id not in applied_ids]
    dedup_count = len(quick_apply_listings) - len(deduped)
    if dedup_count:
        logger.info("Filtered out %d already-applied jobs", dedup_count)

    logger.info(
        "Total: %d listings, %d after dedup",
        len(all_listings), len(deduped),
    )

    return deduped
