"""
Job search module — find and parse LinkedIn job listings.

Ported from runAiBot.py (apply_to_jobs, get_job_main_details, get_job_description,
check_blacklist, extract_years_of_experience).

Key differences from original:
- URL-based filter params instead of UI clicks (faster, more reliable)
- DB dedup instead of CSV
- Async Playwright instead of Selenium
"""

import re
import asyncio
import logging
from typing import Optional
from dataclasses import dataclass, field

from app.browser import BrowserEngine
from app import db
from app.config import settings

logger = logging.getLogger("worker.search")

# Experience extraction regex (from original)
RE_EXPERIENCE = re.compile(r"(\d+)\+?\s*(?:years?|yrs?)", re.IGNORECASE)

# LinkedIn filter param mappings — values match LinkedIn's URL params exactly
# Experience level: LinkedIn UI label → f_E param value
EXPERIENCE_LEVEL_MAP = {
    # DB enum values (primary keys)
    "INTERNSHIP": "1",
    "ENTRY_LEVEL": "2",
    "ASSOCIATE": "3",
    "MID_SENIOR_LEVEL": "4",
    "DIRECTOR": "5",
    "EXECUTIVE": "6",
    # Human-readable aliases
    "Internship": "1",
    "Entry level": "2",
    "Associate": "3",
    "Mid-Senior level": "4",
    "Director": "5",
    "Executive": "6",
}

DATE_POSTED_MAP = {
    "Past 24 hours": "r86400",
    "Past week": "r604800",
    "Past month": "r2592000",
    "Any time": "",
}

JOB_TYPE_MAP = {
    # DB enum values (primary keys)
    "FULL_TIME": "F",
    "PART_TIME": "P",
    "CONTRACT": "C",
    "TEMPORARY": "T",
    "INTERNSHIP": "I",
    # Human-readable aliases
    "Full-time": "F",
    "Part-time": "P",
    "Contract": "C",
    "Temporary": "T",
    "Internship": "I",
    "Volunteer": "V",
    "Other": "O",
}

WORK_STYLE_MAP = {
    # DB enum values (primary keys)
    "ON_SITE": "1",
    "REMOTE": "2",
    "HYBRID": "3",
    # Human-readable aliases
    "On-site": "1",
    "Remote": "2",
    "Hybrid": "3",
}

# Normalize work style labels to DB enum names for comparison
WORK_STYLE_NORMALIZE = {
    "remote": "REMOTE",
    "on-site": "ON_SITE",
    "onsite": "ON_SITE",
    "on site": "ON_SITE",
    "hybrid": "HYBRID",
}

# Hardcoded country → geoId map for fallback when DOM resolution fails.
# LinkedIn geoIds are stable numeric identifiers for locations.
COUNTRY_GEOID_MAP = {
    "united states": "103644278",
    "united kingdom": "101165590",
    "germany": "101282230",
    "poland": "105072130",
    "france": "105015875",
    "netherlands": "102890719",
    "spain": "105646813",
    "italy": "103350119",
    "canada": "101174742",
    "australia": "101452733",
    "india": "102713980",
    "brazil": "106057199",
    "sweden": "105117694",
    "norway": "103819153",
    "denmark": "104514075",
    "finland": "100456013",
    "ireland": "104738515",
    "switzerland": "106693272",
    "austria": "103883259",
    "belgium": "100565514",
    "portugal": "100364837",
    "czech republic": "104508036",
    "czechia": "104508036",
    "romania": "106670623",
    "hungary": "100288700",
    "greece": "104677530",
    "turkey": "102105699",
    "israel": "101620260",
    "united arab emirates": "104305776",
    "uae": "104305776",
    "singapore": "102454443",
    "japan": "101355337",
    "south korea": "105149562",
    "mexico": "103323778",
    "argentina": "100446943",
    "colombia": "100876405",
    "chile": "104621616",
    "south africa": "104035573",
    "nigeria": "105365761",
    "new zealand": "104107788",
    "philippines": "103121230",
    "indonesia": "102478259",
    "thailand": "105146118",
    "vietnam": "104195383",
    "malaysia": "106808692",
    "ukraine": "102264497",
    "croatia": "104688944",
    "slovakia": "103196483",
    "bulgaria": "105333783",
    "serbia": "101855366",
    "lithuania": "101464403",
    "latvia": "104341318",
    "estonia": "102974008",
    "iceland": "105238872",
    "luxembourg": "104042105",
}

# Runtime cache for geo ID lookups — avoids redundant DOM interactions within a run
_GEOID_CACHE: dict[str, str] = {}


async def resolve_geo_id(browser: 'BrowserEngine', location: str) -> str | None:
    """
    Resolve a location string to a LinkedIn geoId.

    Strategy:
    1. Check runtime cache for a fast hit
    2. Navigate to LinkedIn jobs search, type location into the search box,
       click the first autocomplete suggestion, extract geoId from URL.
    3. If DOM interaction fails, fall back to COUNTRY_GEOID_MAP.
    4. Cache the result for this run.
    """
    key = location.lower().strip()
    if key in _GEOID_CACHE:
        geo_id = _GEOID_CACHE[key]
        logger.info(f"geoId cache hit: '{location}' → {geo_id}")
        return geo_id

    logger.info(f"Resolving geoId for '{location}' via DOM interaction...")
    page = browser.page

    try:
        # Navigate to the authenticated job search page (not /jobs/ which is a marketing landing)
        await page.goto(
            "https://www.linkedin.com/jobs/search/",
            wait_until="domcontentloaded", timeout=30000,
        )
        await browser.human_delay(2.0, 3.5)

        # DEBUG: Log all inputs on the page to find the right selector
        all_inputs = await page.evaluate("""
            () => {
                const inputs = document.querySelectorAll('input');
                return Array.from(inputs).map(i => ({
                    id: i.id,
                    name: i.name,
                    type: i.type,
                    placeholder: i.placeholder,
                    ariaLabel: i.getAttribute('aria-label'),
                    className: i.className.substring(0, 100)
                }));
            }
        """)
        logger.info(f"DEBUG resolve_geo_id - page URL: {page.url}")
        logger.info(f"DEBUG resolve_geo_id - found {len(all_inputs)} inputs: {all_inputs[:10]}")

        # Find the location input — LinkedIn jobs page has a dedicated location search box
        loc_input = page.locator(
            "input[aria-label*='location' i], "
            "input[aria-label*='city' i], "
            "input[id*='jobs-search-box-location' i], "
            "input[placeholder*='city' i], "
            "input[placeholder*='location' i]"
        )

        if await loc_input.count() == 0:
            logger.warning(f"Location input not found on /jobs/search/ page for '{location}' — trying fallback")
            # Fall back to hardcoded map
            fallback = COUNTRY_GEOID_MAP.get(key)
            if fallback:
                _GEOID_CACHE[key] = fallback
                logger.info(f"geoId fallback (hardcoded): '{location}' → {fallback}")
                return fallback
            logger.warning(f"No fallback geoId for '{location}'")
            return None

        # Clear existing text and type the location
        await loc_input.first.click()
        await browser.human_delay(0.3, 0.6)
        # Triple-click to select all, then clear
        await loc_input.first.click(click_count=3)
        await browser.human_delay(0.2, 0.4)
        await loc_input.first.fill("")
        await browser.human_delay(0.3, 0.5)
        await loc_input.first.type(location, delay=90)
        await browser.human_delay(1.5, 2.5)  # Wait for autocomplete to appear

        # Click the first suggestion from the autocomplete dropdown
        suggestion = page.locator(
            ".basic-typeahead__selectable, "
            "[role='option'], "
            ".search-typeahead-v2__hit, "
            ".jobs-search-box__typeahead-option"
        )

        if await suggestion.count() > 0:
            await suggestion.first.click()
            await browser.human_delay(0.5, 1.0)
        else:
            logger.warning(f"No autocomplete suggestions for '{location}'")
            # Still try to search — press Enter and see if URL has geoId
            await loc_input.first.press("Enter")

        await browser.human_delay(0.5, 1.0)

        # Click the search/find button to trigger navigation
        search_btn = page.locator(
            "button[aria-label*='Search' i], "
            "button[type='submit'], "
            "button.jobs-search-box__submit-button"
        )
        if await search_btn.count() > 0:
            await search_btn.first.click()

        # Wait for navigation to complete
        await browser.human_delay(2.0, 4.0)
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
        current_url = page.url

        # Extract geoId from URL
        geo_match = re.search(r'geoId=(\d+)', current_url)
        if geo_match:
            geo_id = geo_match.group(1)
            _GEOID_CACHE[key] = geo_id
            logger.info(f"Resolved geoId: '{location}' → {geo_id}")
            return geo_id

        logger.warning(f"geoId not found in URL after location search: {current_url}")

    except Exception as e:
        logger.error(f"Failed to resolve geoId for '{location}' via DOM: {e}")

    # Final fallback: hardcoded country map
    fallback = COUNTRY_GEOID_MAP.get(key)
    if fallback:
        _GEOID_CACHE[key] = fallback
        logger.info(f"geoId fallback (hardcoded): '{location}' → {fallback}")
        return fallback

    logger.warning(f"No geoId resolved for '{location}' (DOM + fallback both failed)")
    return None



@dataclass
class JobListing:
    """Represents a parsed job from search results."""
    job_id: str
    title: str
    company: str
    location: str
    work_style: str = ""
    job_url: str = ""
    description: str = ""
    experience_required: int = 0


@dataclass
class SearchConfig:
    """Search parameters loaded from the job filter."""
    search_terms: list[str] = field(default_factory=list)
    location: str = ""
    geo_id: str = ""  # resolved geoId — set by resolve_geo_id()
    experience_levels: list[str] = field(default_factory=list)
    job_types: list[str] = field(default_factory=list)
    work_styles: list[str] = field(default_factory=list)
    date_posted: str = "Past week"
    bad_words: list[str] = field(default_factory=list)
    bad_company_words: list[str] = field(default_factory=list)
    good_company_words: list[str] = field(default_factory=list)
    max_experience: int = -1  # -1 = don't filter
    max_applications: int = 50  # max per run from filter


def _lookup_ci(mapping: dict[str, str], key: str) -> str | None:
    """Case-insensitive lookup in a filter mapping dict."""
    key_lower = key.strip().lower()
    for k, v in mapping.items():
        if k.lower() == key_lower:
            return v
    return None


def build_search_url(keyword: str, config: SearchConfig, start: int = 0) -> str:
    """Build LinkedIn job search URL with ALL filters baked into URL params.
    Uses /jobs/search/ (not /jobs/search-results/) because the latter strips params."""
    from urllib.parse import quote
    base = "https://www.linkedin.com/jobs/search/?"
    params = [
        f"keywords={quote(keyword)}",
        "f_AL=true",  # Easy Apply only
        "origin=JOB_SEARCH_PAGE_JOB_FILTER",
        "refresh=true",
        "sortBy=R",  # Sort by relevance
        "spellCorrectionEnabled=true",
    ]

    # Experience levels → f_E=2,3,4
    if config.experience_levels:
        exp_vals = []
        for lvl in config.experience_levels:
            val = _lookup_ci(EXPERIENCE_LEVEL_MAP, lvl)
            if val:
                exp_vals.append(val)
        if exp_vals:
            params.append(f"f_E={','.join(exp_vals)}")

    # Date posted → f_TPR=r604800
    if config.date_posted:
        tpr = _lookup_ci(DATE_POSTED_MAP, config.date_posted)
        if tpr:
            params.append(f"f_TPR={tpr}")

    # Job types → f_JT=F,C,P
    if config.job_types:
        jt_vals = []
        for jt in config.job_types:
            val = _lookup_ci(JOB_TYPE_MAP, jt)
            if val:
                jt_vals.append(val)
        if jt_vals:
            params.append(f"f_JT={','.join(jt_vals)}")

    # Work style → f_WT=2,3
    if config.work_styles:
        wt_vals = []
        for ws in config.work_styles:
            val = _lookup_ci(WORK_STYLE_MAP, ws)
            if val:
                wt_vals.append(val)
        if wt_vals:
            params.append(f"f_WT={','.join(wt_vals)}")

    # Location → geoId
    if config.geo_id:
        params.append(f"geoId={config.geo_id}")

    # Pagination → start=25 (25 jobs per page)
    if start > 0:
        params.append(f"start={start}")

    return base + "&".join(params)





def normalize_work_style(raw: str) -> str:
    """Normalize a work style label from job card to DB enum format.
    E.g. 'Remote' → 'REMOTE', 'On-site' → 'ON_SITE'."""
    return WORK_STYLE_NORMALIZE.get(raw.lower().strip(), raw.upper().strip())


def _ensure_list(val) -> list[str]:
    """Coerce a DB value to a list of strings.
    asyncpg returns text[] as Python list; handle None / str too."""
    if val is None:
        return []
    if isinstance(val, list):
        return [str(v).strip() for v in val if v]
    if isinstance(val, str) and val:
        return [t.strip() for t in val.split(",") if t.strip()]
    return []


def load_search_config(job_filter: dict) -> SearchConfig:
    """Convert a DB job_filter record into a SearchConfig.

    DB columns (Prisma @@map):
      keywords          text[]  → search_terms
      experience_level  text[]  → experience_levels
      job_type          text[]  → job_types
      remote            text[]  → work_styles
      exclude_keywords  text[]  → bad_words
      exclude_companies text[]  → bad_company_words
    """
    return SearchConfig(
        search_terms=_ensure_list(job_filter.get("keywords")),
        location=job_filter.get("location", "") or "",
        experience_levels=_ensure_list(job_filter.get("experience_level")),
        job_types=_ensure_list(job_filter.get("job_type")),
        work_styles=_ensure_list(job_filter.get("remote")),
        date_posted=job_filter.get("date_posted", "Past week") or "Past week",
        bad_words=_ensure_list(job_filter.get("exclude_keywords")),
        bad_company_words=_ensure_list(job_filter.get("exclude_companies")),
        good_company_words=[],
        max_experience=job_filter.get("max_experience", -1) or -1,
        max_applications=job_filter.get("max_applications_per_run", 50) or 50,
    )


def extract_years_of_experience(text: str) -> int:
    """Extract max years of experience from job description (ported from original)."""
    matches = RE_EXPERIENCE.findall(text)
    if not matches:
        return 0
    # Filter out unrealistic values (>12 years is likely not entry/mid)
    valid = [int(m) for m in matches if int(m) <= 12]
    return max(valid) if valid else 0


def check_blacklist(
    description: str, company: str, config: SearchConfig
) -> tuple[bool, Optional[str]]:
    """
    Check if job description or company contains blacklisted words.
    Returns (should_skip, reason).
    """
    desc_lower = description.lower()
    company_lower = company.lower()

    # Check good words first (bypass blacklist)
    for word in config.good_company_words:
        if word.lower() in desc_lower:
            return False, None

    # Check bad company words
    for word in config.bad_company_words:
        if word.lower() in company_lower:
            return True, f"Company contains blacklisted word: {word}"

    # Check bad description words
    for word in config.bad_words:
        if word.lower() in desc_lower:
            return True, f"Description contains blacklisted word: {word}"

    return False, None


async def parse_job_listings(browser: BrowserEngine) -> list[JobListing]:
    """
    Parse job cards from the current search results page.

    LinkedIn's new React UI (2026) uses obfuscated CSS classes and NO semantic
    data attributes on cards. However, each card contains a dismiss button with
    a `data-view-tracking-scope` attribute that embeds the job URN:
        urn:li:fs_normalized_jobPosting:XXXXXXXXXX
    We extract job IDs from this, then read title/company/location from the
    card's <p> tag structure.
    """
    page = browser.page
    jobs = []

    # Wait for page content to be fully rendered (React SPA)
    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    await asyncio.sleep(3)

    # Single JS evaluation to extract ALL job data from the DOM
    raw_jobs = await page.evaluate("""
        () => {
            const jobs = [];
            const seenIds = new Set();

            // Strategy 1 (New UI 2026): Find dismiss buttons with aria-label
            // Pattern: aria-label="Dismiss <Title> job"
            // These buttons sit inside data-view-tracking-scope elements
            // that contain the jobPosting URN encoded as a byte buffer.
            const dismissBtns = document.querySelectorAll('button[aria-label^="Dismiss "]');
            for (const btn of dismissBtns) {
                const ariaLabel = btn.getAttribute('aria-label') || '';
                // Extract title from "Dismiss <Title> job"
                const titleMatch = ariaLabel.match(/^Dismiss (.+?) job$/);
                if (!titleMatch) continue;
                let title = titleMatch[1];

                // LinkedIn's new UI sometimes doubles the title in aria-label
                // e.g. "Full Stack EngineerFull Stack Engineer"
                // Detect and fix: check multiple split points to handle ±1 whitespace
                if (title.length >= 6) {
                    const len = title.length;
                    for (let split = Math.floor(len / 2) - 1; split <= Math.ceil(len / 2) + 1 && split < len; split++) {
                        if (split < 3) continue;
                        const first = title.slice(0, split).trim();
                        const second = title.slice(split).trim();
                        if (first.length >= 3 && first === second) {
                            title = first;
                            break;
                        }
                    }
                }

                // Find job ID by decoding the byte buffer in data-view-tracking-scope
                let jobId = null;
                const scopeEl = btn.closest('[data-view-tracking-scope]') || btn.querySelector('[data-view-tracking-scope]') || btn;
                const scope = scopeEl.getAttribute('data-view-tracking-scope') || btn.getAttribute('data-view-tracking-scope') || '';
                if (scope) {
                    try {
                        // The scope contains JSON with a Buffer: {"type":"Buffer","data":[...]}
                        // Decode the buffer bytes to find jobPosting URN
                        const dataMatch = scope.match(/"data":\\[([\\d,]+)\\]/);
                        if (dataMatch) {
                            const bytes = dataMatch[1].split(',').map(Number);
                            const decoded = String.fromCharCode(...bytes);
                            const urnMatch = decoded.match(/jobPosting:(\\d+)/);
                            if (urnMatch) {
                                jobId = urnMatch[1];
                            }
                        }
                    } catch(e) {}
                }

                if (!jobId) continue;
                if (seenIds.has(jobId)) continue;
                seenIds.add(jobId);

                // Walk up to find card container (has <figure> for logo + multiple <p> tags)
                let card = btn;
                for (let i = 0; i < 10 && card; i++) {
                    if (card.querySelector && card.querySelector('figure') && card.querySelectorAll('p').length >= 2) {
                        break;
                    }
                    card = card.parentElement;
                }
                if (!card) continue;

                // Extract company and location from <p> tags
                const pTags = card.querySelectorAll('p');
                const texts = Array.from(pTags).map(p => p.textContent?.trim()).filter(t => t && t.length > 1);
                // texts[0] = title, texts[1] = company, texts[2] = location
                const company = texts[1] || '';
                let location = '';
                let workStyle = '';
                if (texts.length >= 3) {
                    const locRaw = texts[2];
                    const parenMatch = locRaw.match(/^(.+?)\\s*\\(([^)]+)\\)$/);
                    if (parenMatch) {
                        location = parenMatch[1].trim();
                        workStyle = parenMatch[2].trim();
                    } else {
                        location = locRaw;
                    }
                }

                // Skip already-applied jobs
                const cardText = card.textContent || '';
                if (cardText.includes('Applied')) continue;

                jobs.push({
                    job_id: jobId,
                    title: title,
                    company: company,
                    location: location,
                    work_style: workStyle,
                    job_url: 'https://www.linkedin.com/jobs/view/' + jobId,
                    _debug_texts: jobs.length < 3 ? texts.slice(0, 6) : undefined
                });
            }

            // Strategy 2 (Old UI fallback): li[data-occludable-job-id]
            if (jobs.length === 0) {
                const oldCards = document.querySelectorAll('li[data-occludable-job-id]');
                for (const li of oldCards) {
                    const jobId = li.getAttribute('data-occludable-job-id');
                    if (!jobId || seenIds.has(jobId)) continue;
                    seenIds.add(jobId);

                    const linkEl = li.querySelector('a');
                    const title = linkEl?.textContent?.trim()?.split('\\n')[0]?.trim() || '';
                    const subtitleEl = li.querySelector('.artdeco-entity-lockup__subtitle');
                    let company = '', location = '', workStyle = '';
                    if (subtitleEl) {
                        const parts = subtitleEl.textContent.split(' \\u00b7 ');
                        company = parts[0]?.trim() || '';
                        if (parts[1]) {
                            const locRaw = parts[1].trim();
                            const parenMatch = locRaw.match(/^(.+?)\\s*\\(([^)]+)\\)$/);
                            if (parenMatch) {
                                location = parenMatch[1].trim();
                                workStyle = parenMatch[2].trim();
                            } else {
                                location = locRaw;
                            }
                        }
                    }

                    const footer = li.querySelector('.job-card-container__footer-job-state');
                    if (footer?.textContent?.includes('Applied')) continue;

                    jobs.push({
                        job_id: jobId.trim(), title, company, location, work_style: workStyle,
                        job_url: 'https://www.linkedin.com/jobs/view/' + jobId.trim()
                    });
                }
            }

            // Diagnostic: if still 0 jobs, dump page info
            if (jobs.length === 0) {
                const allBtns = document.querySelectorAll('button[aria-label]');
                const dismissLabels = Array.from(allBtns)
                    .filter(b => b.getAttribute('aria-label')?.startsWith('Dismiss'))
                    .map(b => b.getAttribute('aria-label'))
                    .slice(0, 5);
                const trackingCount = document.querySelectorAll('[data-view-tracking-scope]').length;
                const pageUrl = window.location.href;
                return { _diag: true, dismissLabels, trackingCount, pageUrl,
                         bodyLen: document.body?.textContent?.length || 0 };
            }

            return jobs;
        }
    """)

    # Handle diagnostics
    if isinstance(raw_jobs, dict) and raw_jobs.get('_diag'):
        logger.warning(f"Parser diagnostic: {raw_jobs}")
        return jobs

    logger.info(f"Parsed {len(raw_jobs)} jobs from page")
    # Log raw p-tag text for first 3 jobs to debug work_style extraction
    for i, raw in enumerate(raw_jobs[:3]):
        if raw.get('_debug_texts'):
            logger.info(f"  Raw[{i}] p-tags: {raw['_debug_texts']}")

    for raw in raw_jobs:
        try:
            jobs.append(JobListing(
                job_id=raw["job_id"],
                title=raw.get("title", ""),
                company=raw.get("company", ""),
                location=raw.get("location", ""),
                work_style=raw.get("work_style", ""),
                job_url=raw.get("job_url", ""),
            ))
        except Exception as e:
            logger.warning(f"Failed to parse job from JS data: {e}")

    return jobs


class PageCrashedError(Exception):
    """Raised when the browser page has crashed and cannot recover."""
    pass


async def click_job_card(browser: BrowserEngine, job: JobListing) -> bool:
    """Navigate to a job and wait for it to fully render.
    
    Uses currentJobId param when on search page (preserves filters),
    falls back to direct /jobs/view/ URL otherwise.
    Waits for networkidle to ensure React SPA finishes rendering.
    
    Raises PageCrashedError if the browser page has crashed (unrecoverable).
    """
    page = browser.page
    try:
        current_url = page.url
        if f"currentJobId={job.job_id}" in current_url:
            return True  # Already viewing this job

        # Build target URL
        if "/jobs/search/" in current_url:
            import re
            if "currentJobId=" in current_url:
                target_url = re.sub(r'currentJobId=\d+', f'currentJobId={job.job_id}', current_url)
            else:
                target_url = f"{current_url}&currentJobId={job.job_id}"
        else:
            target_url = job.job_url

        # Navigate with retry (LinkedIn can be slow in headless Docker)
        for attempt in range(2):
            try:
                await page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass  # Best-effort — don't fail if networkidle times out
                await browser.human_delay(2.0, 3.5)
                return True
            except Exception as nav_err:
                err_str = str(nav_err)
                if "Page crashed" in err_str or "Target closed" in err_str:
                    raise
                if attempt == 0 and "Timeout" in err_str:
                    logger.warning(f"Job card {job.job_id} navigation timeout, retrying...")
                    continue
                raise
    except Exception as e:
        err_str = str(e)
        if "Page crashed" in err_str or "Target closed" in err_str:
            logger.error(f"Page crashed while navigating to job {job.job_id} — aborting remaining jobs on this page")
            raise PageCrashedError(f"Page crashed: {e}")
        logger.warning(f"Failed to click job card {job.job_id}: {e}")
    return False


async def get_job_description(browser: BrowserEngine) -> str:
    """Extract the job description text from the detail panel.
    Works on both search results detail pane and standalone job pages."""
    page = browser.page
    # Try multiple selectors (search pane + standalone page + obfuscated 2026 UI)
    for sel in [
        ".jobs-box__html-content",
        ".jobs-description-content",
        ".jobs-description__content",
        "#job-details",
        "[class*='description']",
    ]:
        try:
            el = await page.query_selector(sel)
            if el:
                text = await el.text_content() or ""
                if len(text.strip()) > 50:  # Must be actual content, not just a label
                    return text.strip()
        except Exception:
            continue
    return ""


# Combined selector for Easy Apply button — tries all known variants at once
# IMPORTANT: exclude artdeco-pill filter buttons (searchFilter_applyWithLinkedin)
_EASY_APPLY_CSS = ", ".join([
    "button.jobs-apply-button",
    "button.jobs-apply-button--top-card",
    ".jobs-s-apply button",
    ".jobs-apply-button--top-card",
])
# Broadest fallback (Playwright text selector, not CSS)
# MUST exclude filter pills that also contain "Easy Apply" text
_EASY_APPLY_TEXT = ", ".join([
    "button.jobs-apply-button:has-text('Easy Apply')",
    "button.jobs-apply-button:has-text('Łatwe aplikowanie')",       # Polish
    "button.jobs-apply-button:has-text('Solicitud sencilla')",      # Spanish
    "button.jobs-apply-button:has-text('Candidature simplifiée')",  # French
    "button.jobs-apply-button:has-text('Einfache Bewerbung')",      # German
    "button.jobs-apply-button:has-text('Candidatura semplice')",    # Italian
    "button.jobs-apply-button:has-text('Eenvoudig solliciteren')",  # Dutch
    "button.jobs-apply-button:has-text('Candidatura simplificada')",  # Portuguese
])

# Combined selector for the Easy Apply modal
_MODAL_CSS = ", ".join([
    ".jobs-easy-apply-modal",
    ".artdeco-modal",
    "[data-test-modal]",
    "dialog[open]",
])


async def has_easy_apply_button(browser: BrowserEngine) -> bool:
    """Check if the Easy Apply button is present and enabled for the current job.
    
    Waits up to 8s for the button to appear (LinkedIn's React SPA needs
    time to render the detail pane after page.goto).
    """
    page = browser.page

    # Strategy 1: wait for any of the known CSS selectors (8s — generous for React render)
    try:
        btn = await page.wait_for_selector(_EASY_APPLY_CSS, timeout=8000)
        if btn:
            disabled = await btn.get_attribute("disabled")
            aria_disabled = await btn.get_attribute("aria-disabled")
            if disabled is not None or aria_disabled == "true":
                logger.info("Easy Apply button found but DISABLED (already applied)")
                return False
            text = (await btn.text_content() or "").strip()
            logger.info(f"Easy Apply button found via CSS (text: '{text}')")
            return True
    except Exception:
        pass

    # Strategy 2: Playwright text selector (catches renamed/obfuscated buttons in 2026 UI)
    try:
        fallback = page.locator(_EASY_APPLY_TEXT).first
        if await fallback.count() > 0:
            if await fallback.is_disabled():
                logger.info("Easy Apply button found via text selector but DISABLED")
                return False
            # Scroll button into view to prevent stale-element issues later
            try:
                await fallback.scroll_into_view_if_needed(timeout=3000)
            except Exception:
                pass
            logger.info("Easy Apply button found via text fallback selector")
            return True
    except Exception:
        pass

    # Debug: take screenshot + dump buttons so we can see what the headless browser actually renders
    logger.info(f"No Easy Apply button found. Page URL: {page.url}")
    try:
        screenshot_path = await browser.take_screenshot(f"no_easy_apply_{page.url.split('/')[-1][:20]}")
        logger.info(f"Debug screenshot saved: {screenshot_path}")
    except Exception:
        pass
    try:
        buttons_info = await page.evaluate("""
            () => {
                const btns = document.querySelectorAll('button');
                return Array.from(btns)
                    .filter(b => b.textContent && b.textContent.trim().length > 0 && b.textContent.trim().length < 50)
                    .slice(0, 15)
                    .map(b => ({
                        text: b.textContent.trim().substring(0, 40),
                        cls: b.className.substring(0, 60),
                        ariaLabel: (b.getAttribute('aria-label') || '').substring(0, 60)
                    }));
            }
        """)
        logger.info(f"Page buttons: {buttons_info}")
    except Exception:
        pass

    return False


async def click_easy_apply(browser: BrowserEngine) -> bool:
    """Click the Easy Apply button. Returns True if the modal opened.
    
    Uses Playwright locator (not ElementHandle) to avoid staleness issues
    between detection and click.
    
    Tries text selector FIRST (most reliable on LinkedIn's 2026 UI where
    CSS classes are obfuscated), then CSS selectors as fallback.
    Includes retry with scroll-into-view to handle React re-renders.
    """
    page = browser.page

    # Build ordered list of selectors: CSS first (specific), text last (broad)
    # IMPORTANT: never match artdeco-pill filter buttons at the top of search
    selectors = [
        ("button.jobs-apply-button", "CSS .jobs-apply-button"),
        ("button.jobs-apply-button--top-card", "CSS --top-card"),
        (".jobs-s-apply button", "CSS .jobs-s-apply"),
        ("button.jobs-apply-button:has-text('Easy Apply')", "CSS+text apply-button"),
        # i18n text fallbacks for Easy Apply button
        ("button.jobs-apply-button:has-text('Łatwe aplikowanie')", "CSS+text apply-button (PL)"),
        ("button.jobs-apply-button:has-text('Solicitud sencilla')", "CSS+text apply-button (ES)"),
        ("button.jobs-apply-button:has-text('Candidature simplifiée')", "CSS+text apply-button (FR)"),
        ("button.jobs-apply-button:has-text('Einfache Bewerbung')", "CSS+text apply-button (DE)"),
        ("button.jobs-apply-button:has-text('Candidatura semplice')", "CSS+text apply-button (IT)"),
        ("button.jobs-apply-button:has-text('Eenvoudig solliciteren')", "CSS+text apply-button (NL)"),
        ("button.jobs-apply-button:has-text('Candidatura simplificada')", "CSS+text apply-button (PT)"),
        # Last resort: aria-label (any language)
        ("button[aria-label*='Easy Apply']:not(.artdeco-pill)", "CSS aria-label (no pill)"),
        ("button[aria-label*='Łatwe aplikowanie']:not(.artdeco-pill)", "aria-label (PL)"),
    ]

    # Retry up to 2 times — React SPA can re-render between has_easy_apply_button and click
    for attempt in range(1, 3):
        for selector, label in selectors:
            try:
                loc = page.locator(selector).first
                cnt = await loc.count()
                if cnt > 0:
                    disabled = await loc.is_disabled()
                    btn_text = ""
                    try:
                        btn_text = (await loc.text_content() or "").strip()[:40]
                    except Exception:
                        pass
                    logger.info(f"  [{label}] count={cnt} disabled={disabled} text='{btn_text}'")
                    # disabled check removed — try clicking, modal check catches failures
                    # Scroll into view to ensure button is clickable
                    try:
                        await loc.scroll_into_view_if_needed(timeout=3000)
                    except Exception:
                        pass
                    # Try normal click first, then force click if that fails
                    try:
                        await loc.click(timeout=5000)
                    except Exception as click_err:
                        logger.warning(f"  [{label}] normal click failed: {click_err}")
                        try:
                            logger.info(f"  [{label}] trying force click...")
                            await loc.click(force=True, timeout=3000)
                        except Exception as force_err:
                            logger.warning(f"  [{label}] force click also failed: {force_err}")
                            continue
                    await browser.human_delay(1.0, 2.0)
                    # Wait for modal
                    try:
                        await page.wait_for_selector(_MODAL_CSS, timeout=5000)
                    except Exception:
                        logger.warning(f"Clicked {label} but modal did not appear (attempt {attempt})")
                        continue

                    # Modal appeared — but it might be the safety tips dialog, not the form
                    # Check for "Continue applying" button and dismiss if present
                    try:
                        continue_btn = page.locator(', '.join([
                            'button:has-text("Continue applying")',
                            'button:has-text("Kontynuuj aplikowanie")',  # Polish
                            'button:has-text("Continuar con la solicitud")',  # Spanish
                            'button:has-text("Continuer à postuler")',  # French
                            'button:has-text("Weiter bewerben")',  # German
                            'button:has-text("Continuar a candidatura")',  # Portuguese
                            'button:has-text("Doorgaan met solliciteren")',  # Dutch
                            'button:has-text("Continua a candidarti")',  # Italian
                        ])).first
                        if await continue_btn.count() > 0:
                            logger.info("Safety tips dialog detected — clicking 'Continue applying'")
                            await continue_btn.click(timeout=3000)
                            await browser.human_delay(1.5, 2.5)
                            # Wait for the actual Easy Apply form modal to appear
                            try:
                                await page.wait_for_selector(_MODAL_CSS, timeout=5000)
                            except Exception:
                                logger.warning(f"Form modal did not appear after dismissing safety tips (attempt {attempt})")
                                continue
                    except Exception:
                        pass  # no safety tips, proceed normally

                    logger.info(f"Easy Apply modal opened via {label} (attempt {attempt})")
                    return True
            except Exception as outer_err:
                logger.warning(f"  [{label}] outer exception: {outer_err}")
                continue

        # Brief wait before retry to let React SPA settle
        if attempt < 2:
            logger.info(f"click_easy_apply: retrying after brief wait (attempt {attempt} found no clickable button)")
            await browser.human_delay(2.0, 3.0)

    logger.warning("click_easy_apply: no clickable button found after 2 attempts")
    return False


async def go_to_next_page(browser: BrowserEngine, search_url: str, current_page: int) -> bool:
    """Navigate to the next results page via URL params.
    LinkedIn uses &start=N where N is the offset (25 per page).
    Returns True if navigation succeeded and new jobs exist."""
    next_start = current_page * 25  # page 1 → start=25, page 2 → start=50, etc.
    
    # Build the next page URL by replacing/adding the start param
    if "&start=" in search_url:
        import re
        next_url = re.sub(r'&start=\d+', f'&start={next_start}', search_url)
    else:
        next_url = f"{search_url}&start={next_start}"
    
    logger.info(f"Paginating to page {current_page + 1} via URL: start={next_start}")
    
    try:
        await browser.page.goto(next_url, wait_until="domcontentloaded", timeout=30000)
        await browser.human_delay(2.0, 3.0)
        
        # Verify we got results (not an empty page)
        try:
            await browser.page.wait_for_selector(
                '.job-card-container, .jobs-search-results__list-item, [data-job-id]',
                timeout=8000
            )
            return True
        except Exception:
            logger.info(f"No job cards found on page {current_page + 1} — end of results")
            return False
    except Exception as e:
        logger.warning(f"Navigation to page {current_page + 1} failed: {e}")
        return False


async def check_daily_limit(browser: BrowserEngine) -> bool:
    """Check if LinkedIn's daily Easy Apply limit has been reached.

    Detects both:
    1. Inline feedback message ("exceeded the daily application limit")
    2. Modal dialog ("You reached today's Easy Apply limit")
    """
    page = browser.page
    try:
        feedback = await page.query_selector(".artdeco-inline-feedback__message")
        if feedback:
            text = await feedback.text_content() or ""
            if "exceeded the daily application limit" in text:
                logger.warning("Daily Easy Apply limit reached (inline feedback)!")
                return True
    except Exception:
        pass

    # Modal variant — LinkedIn shows a dialog with "You reached today's Easy Apply limit"
    try:
        modal_texts = await page.evaluate("""
            () => {
                const modals = document.querySelectorAll(
                    '.artdeco-modal, [role="dialog"], [role="alertdialog"], .artdeco-modal__content'
                );
                return Array.from(modals).map(m => (m.textContent || '').substring(0, 300));
            }
        """)
        for text in (modal_texts or []):
            lower = text.lower()
            if "easy apply limit" in lower or "reached today" in lower and "apply" in lower:
                logger.warning("Daily Easy Apply limit reached (modal dialog)!")
                # Try to dismiss the modal
                try:
                    got_it = page.locator('button:has-text("Got it"), button:has-text("OK"), button:has-text("Rozumiem")')
                    if await got_it.count() > 0:
                        await got_it.first.click(timeout=3000)
                except Exception:
                    pass
                return True
    except Exception:
        pass

    return False
