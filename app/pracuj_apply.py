"""
Pracuj.pl apply module — detail page scraping, relevance scoring, form verification,
CV selection, application submission, and multi-apply bonus panel handling.

Mirrors the structure of apply.py (LinkedIn apply module).
"""

from __future__ import annotations
from urllib.parse import urlparse

def _resolve_resume_path(path: str) -> str:
    """Resolve a relative uploads/ resume path to absolute VPS path."""
    if not path:
        return path
    if os.path.isabs(path):
        return path
    # uploads/resumes/... → /opt/easyapply/uploads/resumes/...
    if path.startswith("uploads/"):
        return os.path.join("/opt/easyapply", path)
    return path



import asyncio
import logging
import random
import re

import os
import shutil
from typing import Optional, Union
from playwright.async_api import Page
from app.pracuj_auth import login
from app.pracuj_form_filler import handle_questionnaire, handle_kwestionariusz

from app.pracuj_search import PracujJobListing
from app import db

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MIN_RELEVANCE_SCORES = {"relaxed": 3, "balanced": 5, "strict": 7}

def _enrich_profile_with_filter(page, profile: dict) -> dict:
    """Add run filter preferences to profile so form fillers can use them."""
    work_mode = getattr(page.context, "_pracuj_work_mode", [])
    contract_type = getattr(page.context, "_pracuj_contract_type", "")
    exp_level = getattr(page.context, "_pracuj_experience_level", "")
    if work_mode:
        mode_map = {"zdalna": "remote/zdalnie", "hybrydowa": "hybrid/hybrydowo", "stacjonarna": "office/z biura"}
        profile["preferred_work_mode"] = ", ".join(mode_map.get(w, w) for w in work_mode)
    if contract_type:
        ct_map = {"3": "B2B", "2": "Umowa o pracę (UoP)", "1": "Umowa zlecenie"}
        types = [ct_map.get(c.strip(), c.strip()) for c in contract_type.split(",")]
        profile["preferred_contract_type"] = ", ".join(types)
    if exp_level:
        el_map = {"4": "mid", "18": "senior", "3": "junior", "17": "expert/lead"}
        levels = [el_map.get(e.strip(), e.strip()) for e in exp_level.split(",")]
        profile["preferred_experience_level"] = ", ".join(levels)
    return profile


# Detail page selectors — Pracuj has no single "description" section
# Content is split across responsibilities, requirements, offered, benefits
DESCRIPTION_SELECTORS = [
    '[data-test="section-responsibilities"]',
    '[data-test="section-requirements"]',
    '[data-test="section-offered"]',
    '[data-test="section-benefits"]',
]
# Fallback: the whole offer view
OFFER_VIEW_SELECTOR = '[data-test="section-offerview"]' 

TECHNOLOGY_SELECTOR = '[data-test="section-technologies"] li'
REQUIREMENTS_SELECTOR = '[data-test="section-requirements"] li'
RESPONSIBILITIES_SELECTOR = '[data-test="section-responsibilities"] li'

# Apply button selectors — Pracuj uses <a> anchor links, not form buttons
APPLY_PANEL_SELECTOR = '[data-test="section-quick-applying-footer"], [data-test="section-quick-applying-sidebar"], [data-test="section-applying"]'
APPLY_BUTTON_SELECTOR = '[data-test="anchor-apply"]'
APPLY_BUTTON_TEXT = "Aplikuj"

# Multi-apply panel
MULTI_APPLY_TEXT = "Pokaż 5 ofert"

# Success indicators after submission
SUCCESS_INDICATORS = ["Twoja aplikacja", "Aplikowałeś", "Gratulacje", "Wysłano", "Zaaplikowano", "Pracodawca otrzymał", "udało się", "aplikacja została wysłana"]

OFFER_ID_PATTERN = re.compile(r"oferta,(\d+)")


# ---------------------------------------------------------------------------
# Detail page scraping
# ---------------------------------------------------------------------------


async def scrape_job_detail(page: Page, job: PracujJobListing) -> dict:
    """Navigate to job detail page and extract description, technologies, requirements.

    Returns dict with keys: description, technologies, requirements, responsibilities.
    On failure, returns dict with empty description and logs warning.
    """
    try:
        await page.goto(job.job_url, wait_until="domcontentloaded")
        await page.wait_for_timeout(1500)  # Allow dynamic content to render

        # Extract job description — concatenate all content sections
        description_parts = []
        for selector in DESCRIPTION_SELECTORS:
            desc_el = await page.query_selector(selector)
            if desc_el:
                text = (await desc_el.text_content() or "").strip()
                if text:
                    description_parts.append(text)

        description = "\n\n".join(description_parts)

        # Fallback: whole offer view
        if not description:
            offer_el = await page.query_selector(OFFER_VIEW_SELECTOR)
            if offer_el:
                description = (await offer_el.text_content() or "").strip()

        if not description:
            logger.warning("Could not extract description from %s", job.job_url)

        # Extract technologies
        technologies: list[str] = []
        tech_els = await page.query_selector_all(TECHNOLOGY_SELECTOR)
        for el in tech_els:
            text = (await el.text_content() or "").strip()
            if text:
                technologies.append(text)

        # Extract requirements
        requirements: list[str] = []
        req_els = await page.query_selector_all(REQUIREMENTS_SELECTOR)
        for el in req_els:
            text = (await el.text_content() or "").strip()
            if text:
                requirements.append(text)

        # Extract responsibilities
        responsibilities: list[str] = []
        resp_els = await page.query_selector_all(RESPONSIBILITIES_SELECTOR)
        for el in resp_els:
            text = (await el.text_content() or "").strip()
            if text:
                responsibilities.append(text)

        logger.info(
            "Scraped detail for '%s': %d chars description, %d techs, %d reqs",
            job.title,
            len(description),
            len(technologies),
            len(requirements),
        )

        return {
            "description": description,
            "technologies": technologies,
            "requirements": requirements,
            "responsibilities": responsibilities,
        }

    except Exception:
        logger.exception("Failed to scrape detail page for %s", job.job_url)
        return {
            "description": "",
            "technologies": [],
            "requirements": [],
            "responsibilities": [],
        }


# ---------------------------------------------------------------------------
# Relevance scoring (reuses ai_answerer per D-03)
# ---------------------------------------------------------------------------


async def check_relevance(
    job_detail: dict,
    job_title: str,
    keywords: list[str],
    resume_text: str,
    strictness: str,
    user_profile: dict = None,
) -> tuple[bool, int, str]:
    """Score job relevance using existing AI scorer from ai_answerer.py.

    Returns (passes_threshold, score, reasoning).
    """
    from app.ai_answerer import score_job_relevance

    profile = user_profile or {}
    score = await score_job_relevance(
        profile=profile,
        job_description=job_detail.get("description", ""),
        job_title=job_title,
        company=job_detail.get("company", ""),
        search_keywords=keywords,
    )
    reasoning = ""

    threshold = MIN_RELEVANCE_SCORES.get(strictness, 5)
    passes = score >= threshold

    logger.info(
        "Relevance score for '%s': %d/10 (threshold=%d, %s) — %s",
        job_title,
        score,
        threshold,
        "PASS" if passes else "FAIL",
        reasoning[:100],
    )

    return passes, score, reasoning


# ---------------------------------------------------------------------------
# Form verification
# ---------------------------------------------------------------------------


async def verify_prefilled_data(page: Page, user_profile: dict, offer_id: str = "") -> bool:
    """Check that the Aplikuj szybko button is present on the page.

    Pracuj quick apply is one-click — no inline form with pre-filled fields.
    The user's profile data is stored server-side on Pracuj.
    Returns True if apply button found, False if not.
    """
    apply_btns = await page.query_selector_all(APPLY_BUTTON_SELECTOR)
    if apply_btns:
        # Check ALL apply buttons for "ponownie" — Pracuj shows multiple instances
        for btn in apply_btns:
            btn_text = await btn.text_content() or ""
            if "ponownie" in btn_text.lower():
                # Pracuj says already applied — skip regardless of our DB status.
                # Previously we retried FAILED jobs, but the v7 worker is reliable enough
                # that failures are usually unfixable (login walls, broken sites, PIN verification).
                logger.info("Already applied to this job (button says '%s') — skipping", btn_text.strip())
                return "already_applied"
        logger.info("Apply button (anchor-apply) found on page")
        return True

    # Fallback: any element with Aplikuj text
    apply_el = await page.query_selector(f'a:has-text("{APPLY_BUTTON_TEXT}"), button:has-text("{APPLY_BUTTON_TEXT}")')
    if apply_el:
        logger.info("Apply button found via text match")
        return True

    logger.warning("Apply button not found on page")
    return False


# ---------------------------------------------------------------------------
# CV selection
# ---------------------------------------------------------------------------


async def select_cv(page: Page) -> bool:
    """Ensure the correct CV is selected via toggle switch.

    Pracuj uses React Aria switches that don't respond to normal Playwright
    clicks (Camoufox limitation). Uses JS click + aria-checked flip as fallback.
    Returns True if CV selected, False if no CV toggle found.
    """
    try:
        switches = await page.query_selector_all('[role="switch"][data-test="anchor-cv"]')

        if not switches:
            # Also try generic role=switch
            switches = await page.query_selector_all('[role="switch"]')

        if not switches:
            logger.info("No CV toggle switches found — CV likely pre-selected or not applicable")
            return False

        for i, switch in enumerate(switches):
            checked = await switch.get_attribute("aria-checked")
            if i == 0 and checked != "true":
                # React Aria blocks normal clicks — use JS to toggle
                try:
                    await switch.evaluate("""el => {
                        el.click();
                        if (el.getAttribute('aria-checked') !== 'true') {
                            el.setAttribute('aria-checked', 'true');
                            el.dispatchEvent(new MouseEvent('click', {bubbles: true}));
                            el.dispatchEvent(new Event('change', {bubbles: true}));
                        }
                    }""")
                    logger.info("Toggled CV switch ON via JS (switch %d)", i + 1)
                except Exception as e:
                    logger.warning("Could not toggle CV switch %d: %s", i + 1, str(e)[:80])
            elif i == 0:
                logger.info("CV already selected (switch %d)", i + 1)
            elif i > 0 and checked == "true":
                try:
                    await switch.evaluate("el => el.click()")
                except Exception:
                    pass

        return True
    except Exception as e:
        logger.warning("select_cv failed (non-fatal): %s", str(e)[:80])
        return False


# ---------------------------------------------------------------------------
# Application submission
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# CV upload for formularz flow
# ---------------------------------------------------------------------------


def _prepare_pracuj_upload_file(resume_label: str, resume_path: str) -> str:
    """Copy resume to /tmp with the label as filename (preserving extension)."""
    if not os.path.exists(resume_path):
        raise FileNotFoundError(f"Resume file not found: {resume_path}")
    ext = os.path.splitext(resume_path)[1] or ".pdf"
    safe_label = "".join(c for c in resume_label if c not in r'\/:*?"<>|').strip()
    if not safe_label:
        safe_label = "Resume"
    import tempfile
    upload_path = os.path.join(tempfile.gettempdir(), f"{safe_label}{ext}")
    shutil.copy2(resume_path, upload_path)
    return upload_path


async def select_or_upload_cv_pracuj(
    page,
    resume_label: Optional[str],
    resume_path: Optional[str],
    needs_sync: bool = True,
) -> Union[None, bool, str]:
    """Handle CV on Pracuj formularz page.

    Returns:
        None        - not on a formularz page or no CV section found
        True        - correct CV already selected (no action needed)
        "uploaded"  - new CV uploaded successfully
        False       - CV section found but upload failed
    """
    if not resume_label or not resume_path:
        return None

    try:
        # Detect CV section via detach button or "Dodaj CV" label
        detach_btn = page.locator('[data-test="button-fileDetach"]')
        cv_label_el = page.locator(
            'label:has-text("Dodaj CV"), '
            'h3:has-text("Dodaj CV"), '
            'p:has-text("Dodaj CV")'
        )

        detach_count = await detach_btn.count()
        cv_label_count = await cv_label_el.count()

        if detach_count == 0 and cv_label_count == 0:
            return None

        logger.info(
            "Pracuj CV section found (detach_btn=%d, cv_label=%d, needsSync=%s)",
            detach_count, cv_label_count, needs_sync,
        )

        # Read current CV filename from first <strong> that looks like a filename
        current_cv_name = ""
        try:
            strong_els = page.locator("strong")
            for i in range(min(await strong_els.count(), 20)):
                text = (await strong_els.nth(i).text_content(timeout=1000) or "").strip()
                if text and (
                    ".pdf" in text.lower()
                    or ".doc" in text.lower()
                    or (len(text) > 4 and "_" in text)
                ):
                    current_cv_name = text
                    break
        except Exception:
            pass

        logger.info("Current CV on page: %r | resume_label: %r", current_cv_name, resume_label)

        def _strip_ext(name: str) -> str:
            return os.path.splitext(name)[0].lower().strip()

        label_base = _strip_ext(resume_label)
        current_base = _strip_ext(current_cv_name) if current_cv_name else ""

        if current_cv_name and label_base == current_base and not needs_sync:
            logger.info("Pracuj CV already correct, no upload needed")
            return True

        # Click detach/change button to reveal upload UI
        if detach_count > 0:
            await detach_btn.first.click()
            logger.info("Clicked zmien lub odrzuc plik")
            await asyncio.sleep(1.5)

        # Prepare local file copy with correct label name
        try:
            upload_path = _prepare_pracuj_upload_file(resume_label, resume_path)
        except FileNotFoundError as e:
            logger.error("Cannot upload CV: %s", e)
            return False

        uploaded = False

        # Attempt 1: file chooser via upload button
        try:
            upload_trigger = page.locator(
                '[data-test="button-fileUpload"], '
                'button:has-text("Prześlij"), '
                'label:has-text("Przeciągnij"), '
                'label:has-text("prześlij")'
            )
            if await upload_trigger.count() > 0:
                async with page.expect_file_chooser(timeout=5000) as fc_info:
                    await upload_trigger.first.click()
                file_chooser = await fc_info.value
                await file_chooser.set_files(upload_path)
                logger.info("Uploaded CV via file chooser: %s", upload_path)
                uploaded = True
        except Exception as e:
            logger.debug("File chooser approach failed: %s", e)

        # Attempt 2: set_input_files on hidden file input
        if not uploaded:
            try:
                file_input = page.locator('input[type="file"]')
                if await file_input.count() > 0:
                    await file_input.first.set_input_files(upload_path)
                    logger.info("Uploaded CV via set_input_files: %s", upload_path)
                    uploaded = True
            except Exception as e:
                logger.debug("set_input_files fallback failed: %s", e)

        if not uploaded:
            logger.warning("Could not find upload UI on Pracuj formularz")
            return False

        await asyncio.sleep(2)

        try:
            body_text = (await page.text_content("body") or "").lower()
            basename = os.path.basename(upload_path).lower()
            if resume_label.lower() in body_text or basename in body_text:
                logger.info("CV upload confirmed in page: %s", resume_label)
            else:
                logger.info("CV uploaded (name not yet visible in body): %s", resume_label)
        except Exception:
            pass

        return "uploaded"

    except Exception as e:
        logger.exception("Unexpected error in select_or_upload_cv_pracuj: %s", e)
        return False


async def _reauth_if_needed(page, url_before: str) -> bool:
    """Handle login.pracuj.pl redirect during apply — re-authenticate and return to apply flow."""
    current_url = page.url
    if "login.pracuj.pl" not in current_url:
        return False

    logger.warning("Apply redirected to login page — session expired. Re-authenticating...")
    try:
        from app import db as apply_db
        from app.pracuj_auth import decrypt_credential

        user_id = getattr(page.context, '_pracuj_user_id', None)
        if not user_id:
            logger.error("No user_id available for re-auth")
            return False

        creds = await apply_db.get_pracuj_credentials(user_id)
        if not creds:
            logger.error("No credentials for re-auth")
            return False

        email = decrypt_credential(creds["email_encrypted"], creds["email_iv"])
        password = decrypt_credential(creds["password_encrypted"], creds["password_iv"])

        await page.wait_for_timeout(1500)

        # Email
        email_field = page.locator('input[data-test="login-input-email"], input[name="Login"], input[type="email"]')
        if await email_field.count() > 0:
            await email_field.first.fill(email)
            logger.info("Filled email for re-auth")

        # Click "Dalej"
        next_btn = page.locator('button[data-test="login-submit"], button:has-text("Dalej")')
        if await next_btn.count() > 0:
            await next_btn.first.click()
            await page.wait_for_timeout(1500)

        # Password
        pwd_field = page.locator('input[data-test="login-input-password"], input[name="Password"], input[type="password"]')
        if await pwd_field.count() > 0:
            await pwd_field.first.fill(password)
            logger.info("Filled password for re-auth")

        # Submit
        submit_btn = page.locator('button[data-test="login-submit"], button[type="submit"]')
        if await submit_btn.count() > 0:
            await submit_btn.first.click()
            logger.info("Submitted re-auth login")
            await page.wait_for_timeout(5000)

        return True  # Re-auth attempted
    except Exception as e:
        logger.exception("Re-auth failed: %s", e)
        return False


async def _handle_post_click_flow(page, url_before: str) -> bool:
    """After clicking Aplikuj, handle whatever page we land on (formularz, kwestionariusz, login, dziekujemy).
    
    Returns True only if the application was actually submitted.
    Does NOT check for success — caller verifies via _check_applied().
    """
    # Wait for redirects to fully settle — Pracuj often chains:
    # job page → dziekujemy → kwestionariusz/formularz
    # One-click applies: redirect to dziekujemy happens ~2s after click.
    await page.wait_for_load_state("domcontentloaded")
    await page.wait_for_timeout(2000)
    # If still on job page, wait a bit more for delayed redirect (one-click apply)
    if "pracuj.pl/praca/" in page.url:
        try:
            await page.wait_for_url(
                lambda url: "kwestionariusz" in url or "formularz" in url or "pracuj.pl/praca/" not in url,
                timeout=5000
            )
        except Exception:
            pass  # No redirect — stay with current URL
    await page.wait_for_timeout(1000)
    current_url = page.url
    logger.info("Post-click landed on: %s", current_url[:120])

    # 1. Login redirect — re-auth then re-check
    if "login.pracuj.pl" in current_url:
        reauthed = await _reauth_if_needed(page, url_before)
        if reauthed:
            current_url = page.url
            # After re-auth we might land on formularz, kwestionariusz, or external form — fall through
        else:
            return False

    # 3. Formularz page — submit the pre-filled form
    current_url = page.url
    if "formularz" in current_url or "aplikowanie" in current_url:
        # Check for non-quick-apply interstitial: "Kontynuuj aplikowanie" (Continue applying)
        # This appears when clicking "Aplikuj" (not "Aplikuj szybko") — employer uses external form.
        # After clicking, Pracuj redirects current tab to dziekujemy AND opens external form in new tab.
        # We must catch that new tab here — the original listener in submit_application was already removed.
        try:
            continue_btn = page.locator('button:has-text("Kontynuuj aplikowanie"), a:has-text("Kontynuuj aplikowanie")').first
            if await continue_btn.count() > 0 and await continue_btn.is_visible(timeout=2000):
                logger.info("Interstitial detected — clicking 'Kontynuuj aplikowanie' to proceed to external form")

                # Register new-tab listener BEFORE clicking (click may open external form in new tab)
                import asyncio as _aio
                _new_page_future = _aio.get_event_loop().create_future()
                def _on_new_page(p):
                    if not _new_page_future.done():
                        _new_page_future.set_result(p)
                page.context.on("page", _on_new_page)

                await continue_btn.click(timeout=10000)
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=15000)
                except Exception:
                    pass
                await page.wait_for_timeout(3000)

                # Check if external form opened in new tab
                _ext_page = None
                try:
                    _ext_page = await _aio.wait_for(_aio.shield(_new_page_future), timeout=3.0)
                except (_aio.TimeoutError, Exception):
                    pass
                finally:
                    page.context.remove_listener("page", _on_new_page)

                if _ext_page:
                    logger.info("External form opened in new tab after interstitial: %s", _ext_page.url)
                    try:
                        await _ext_page.wait_for_load_state("domcontentloaded", timeout=15000)
                        user_id = getattr(page.context, '_pracuj_user_id', None)
                        job_desc = getattr(page.context, '_pracuj_job_description', '')
                        cv_path_ctx = getattr(page.context, '_pracuj_resume_path', None)
                        profile = {}
                        if user_id:
                            from app import db as interstitial_db
                            profile = await interstitial_db.get_user_profile(user_id) or {}
                        profile = _enrich_profile_with_filter(page, profile)
                        if not cv_path_ctx and profile.get('resume_path'):
                            cv_path_ctx = _resolve_resume_path(profile['resume_path'])
                            logger.info("cv_path (interstitial new-tab): using onboarding resume fallback: %s", cv_path_ctx)

                        from app.multi_step_handler import handle_multi_step_form
                        result = await handle_multi_step_form(
                            page=_ext_page,
                            user_profile=profile,
                            user_id=user_id,
                            job_description=job_desc,
                            cv_path=cv_path_ctx,
                        )
                        logger.info(
                            "External form (interstitial new-tab) result: %d steps, %d filled, submitted=%s",
                            result.get("steps_completed", 0),
                            result.get("total_filled", 0),
                            result.get("submitted", False),
                        )
                        if result.get("step_summaries"):
                            all_answers = {}
                            for s in result["step_summaries"]:
                                for d in s.get("details", []):
                                    if d.get("status") in ("filled", "ok") and d.get("action") != "click":
                                        key = d.get("label") or d.get("selector", "unknown")
                                        val = d.get("value") or "filled"
                                        # Show original filename for CV uploads, not server path
                                        if d.get("action") == "upload" and "/" in val:
                                            val = val.rsplit("/", 1)[-1]
                                        all_answers[key] = val
                            page.context._pracuj_answers = all_answers

                        try:
                            await _ext_page.close()
                        except Exception:
                            pass

                        if result.get("submitted") and result.get("total_filled", 0) > 0:
                            page.context._vision_handled = True
                            return True
                        if result.get("submitted") and result.get("total_filled", 0) == 0:
                            logger.warning("External form 'submitted' but 0 fields filled — site has no form, marking failed")
                            return False
                        if result.get("total_filled", 0) > 0:
                            logger.warning("Vision filled %d fields but form did NOT submit — marking failed", result.get("total_filled", 0))
                        return False
                    except Exception:
                        logger.exception("Vision pipeline failed for interstitial new-tab form")
                        try:
                            await _ext_page.close()
                        except Exception:
                            pass
                        return False

                # No new tab — check if same-tab redirect to external portal
                current_url = page.url
                logger.info("After interstitial (no new tab): %s", current_url[:120])

                # If we ended up on dziekujemy without going through external form → just CV forwarding, mark success
                if "dziekujemy" in current_url:
                    logger.info("Interstitial led to dziekujemy (CV forwarding only) — success")
                    return True

                # Otherwise fall through to external form handler (section 5.5) for same-tab redirect
        except Exception as e:
            logger.debug("Interstitial check error: %s", e)

        logger.info("Landed on application form — attempting submit")

        # Handle CV upload before filling/submitting the form
        _resume_label = getattr(page.context, "_pracuj_resume_label", None)
        _resume_path = getattr(page.context, "_pracuj_resume_path", None)
        _resume_needs_sync = getattr(page.context, "_pracuj_resume_needs_sync", True)
        _resume_id = getattr(page.context, "_pracuj_resume_id", None)
        if _resume_label and _resume_path:
            cv_result = await select_or_upload_cv_pracuj(
                page, _resume_label, _resume_path, needs_sync=_resume_needs_sync
            )
            logger.info("Pracuj CV result: %s", cv_result)
            if cv_result == "uploaded" and _resume_id:
                try:
                    from app import db as cv_db
                    await cv_db.clear_resume_sync_flag(_resume_id)
                    page.context._pracuj_resume_needs_sync = False
                    logger.info("Cleared needsSync for resume %s", _resume_id)
                except Exception as _e:
                    logger.warning("Could not clear needsSync: %s", _e)

        user_id = getattr(page.context, '_pracuj_user_id', None)
        if user_id:
            try:
                from app import db as form_db
                profile = await form_db.get_user_profile(user_id) or {}
                profile = _enrich_profile_with_filter(page, profile)
                job_desc = getattr(page.context, "_pracuj_job_description", "")
                quest_result = await handle_questionnaire(page, user_id, profile, job_desc)
                if quest_result and isinstance(quest_result, dict):
                    page.context._pracuj_answers = quest_result.get("answers", {})
                return True  # Form was submitted — verify via _check_applied()
            except Exception as e:
                logger.warning("Form submit failed: %s", e)
        # Even if form handler failed, the form page means apply button worked
        # Try clicking submit directly
        submit_btn = page.locator('button[data-test="button-submit"]')
        if await submit_btn.count() > 0:
            await submit_btn.first.click()
            logger.info("Clicked submit button directly")
            await page.wait_for_timeout(3000)
            return True
        return False

    # 4. Kwestionariusz page — fill and submit
    if "kwestionariusz.pracuj.pl" in current_url:
        logger.info("Landed on kwestionariusz — filling")
        user_id = getattr(page.context, '_pracuj_user_id', None)
        if user_id:
            try:
                from app import db as quest_db
                profile = await quest_db.get_user_profile(user_id) or {}
                profile = _enrich_profile_with_filter(page, profile)
                job_desc = getattr(page.context, "_pracuj_job_description", "")
                quest_result = await handle_kwestionariusz(page, user_id, profile, job_desc)
                if quest_result and isinstance(quest_result, dict):
                    page.context._pracuj_answers = quest_result.get("answers", {})
                return True  # Questionnaire submitted — verify via _check_applied()
            except Exception as e:
                logger.warning("Kwestionariusz failed: %s", e)
                page.context._pracuj_questionnaire_failed = True
                return True  # Application was already submitted before questionnaire
        return True  # kwestionariusz page means apply went through

    # 5. Same page, no redirect — the sidebar form might have appeared
    # Wait for sidebar to render before checking
    await page.wait_for_timeout(3000)
    # Log what panels/buttons are visible to help debug misses
    panel = page.locator('[data-test="section-quick-applying-footer"], [data-test="section-quick-applying-sidebar"], [data-test="section-applying"]')
    panel_count = await panel.count()
    logger.info("Sidebar check: %d apply panel(s) found on page after redirect", panel_count)
    submit_btn = page.locator(
        'button[data-test="button-submit"], '
        'button[data-test="buttonSubmit"], '
        'button:has-text("Wyślij formularz"), '
        'button:has-text("Aplikuj"), '
        '[data-test="section-quick-applying-footer"] button, '
        '[data-test="section-quick-applying-sidebar"] button, '
        '[data-test="section-applying"] button'
    )
    if await submit_btn.count() > 0 and await submit_btn.first.is_visible():
        logger.info("Sidebar form visible — clicking submit")
        await submit_btn.first.click()
        await page.wait_for_timeout(3000)
        # Check if we got redirected after submit
        post_submit_url = page.url
        if "kwestionariusz" in post_submit_url:
            if "kwestionariusz" in post_submit_url:
                # Handle questionnaire after form submit
                user_id = getattr(page.context, '_pracuj_user_id', None)
                if user_id:
                    try:
                        from app import db as q2_db
                        profile = await q2_db.get_user_profile(user_id) or {}
                        profile = _enrich_profile_with_filter(page, profile)
                        job_desc = getattr(page.context, "_pracuj_job_description", "")
                        quest_result = await handle_kwestionariusz(page, user_id, profile, job_desc)
                        if quest_result and isinstance(quest_result, dict):
                            page.context._pracuj_answers = quest_result.get("answers", {})
                    except Exception as e:
                        logger.warning("Post-submit kwestionariusz failed: %s", e)
            return True
        # Sidebar submit didn't redirect — might still have worked, check via _check_applied()
        return True

    # 5.5 External portal (same-tab redirect) — try vision pipeline
    # Detect: URL is not pracuj.pl, not login, not dziekujemy, not formularz
    if urlparse(current_url).hostname and not urlparse(current_url).hostname.endswith("pracuj.pl"):
        logger.info("Same-tab redirect to external portal: %s — trying vision pipeline", current_url[:120])
        try:
            user_id = getattr(page.context, '_pracuj_user_id', None)
            job_desc = getattr(page.context, '_pracuj_job_description', '')
            cv_path_ctx = getattr(page.context, '_pracuj_resume_path', None)
            profile = {}
            if user_id:
                from app import db as ext2_db
                profile = await ext2_db.get_user_profile(user_id) or {}
                profile = _enrich_profile_with_filter(page, profile)
            # Fall back to onboarding resume if filter had no specific resume selected
            if not cv_path_ctx and profile.get('resume_path'):
                cv_path_ctx = _resolve_resume_path(profile['resume_path'])
                logger.info("cv_path: using onboarding resume fallback: %s", cv_path_ctx)

            from app.multi_step_handler import handle_multi_step_form
            result = await handle_multi_step_form(
                page=page,
                user_profile=profile,
                user_id=user_id,
                job_description=job_desc,
                cv_path=cv_path_ctx,
            )
            logger.info(
                "External portal vision result: %d steps, %d filled, submitted=%s",
                result.get("steps_completed", 0),
                result.get("total_filled", 0),
                result.get("submitted", False),
            )
            if result.get("step_summaries"):
                all_answers = {}
                for s in result["step_summaries"]:
                    for d in s.get("details", []):
                        if d.get("status") in ("filled", "ok"):
                            if d.get("action") != "click":
                                val = d.get("value") or "filled"
                                if d.get("action") == "upload" and "/" in val:
                                    val = val.rsplit("/", 1)[-1]
                                all_answers[d.get("label") or d.get("selector", "unknown")] = val
                page.context._pracuj_answers = all_answers

            vision_submitted = result.get("submitted", False)
            if vision_submitted:
                page.context._vision_handled = True
            elif result.get("total_filled", 0) > 0:
                logger.warning("Vision filled %d fields but form did NOT submit — marking as failed", result.get("total_filled", 0))
            return vision_submitted
        except Exception:
            logger.exception("Vision pipeline failed for external portal")
            return False

    # 6. No specific handler matched — could be dziekujemy, unknown page, etc.
    # Return True to let _check_applied() make the final call.
    logger.info("No specific post-click handler matched. URL: %s — deferring to _check_applied()", current_url[:120])
    return True


async def _check_applied(page, job_url: str) -> bool:
    """The single source of truth: navigate back to the job page and check for 'Aplikuj ponownie'.
    
    ALWAYS navigates to the job page — never trusts dziekujemy alone (Pracuj sends
    dziekujemy even for external forms that weren't actually submitted).
    """
    try:
        if not job_url:
            logger.warning("No job_url to verify — cannot confirm")
            return False
        
        # ALWAYS navigate back to the job page to check the button state
        logger.info("Verifying application at: %s", job_url)
        await page.goto(job_url, wait_until="domcontentloaded", timeout=15000)
        await page.wait_for_timeout(2000)
        
        # Check for "Aplikuj ponownie" (reapply) button — THE ONLY definitive signal
        body = (await page.text_content("body") or "")
        if "Aplikuj ponownie" in body:
            logger.info("Confirmed: 'Aplikuj ponownie' found — application succeeded")
            return True

        # Not found — application did NOT go through
        logger.warning("NOT confirmed: 'Aplikuj ponownie' not found on %s", job_url)
        return False
    except Exception as e:
        logger.warning("Error checking applied status: %s", e)
        return False


async def submit_application(
    page,
    resume_label: Optional[str] = None,
    resume_path: Optional[str] = None,
    resume_needs_sync: bool = True,
    resume_id: Optional[str] = None,
) -> bool:
    """Click Aplikuj and verify the application was actually submitted.

    Three apply types on Pracuj.pl:
    1. One-click → sidebar pre-filled → auto-submits → dziekujemy page
    2. Formularz + kwestionariusz → form page → AI fills → submits
    3. External redirect → new tab → skip (return False)

    Verification: after any flow, check for 'Aplikuj ponownie' button or dziekujemy URL.
    These are the ONLY two reliable signals that Pracuj accepted the application.
    """
    try:
        # Dismiss overlays (cookie banner, modals)
        for selector in [
            'button:has-text("Akceptuję")',
            'button[data-test="button-submitCookie"]',
        ]:
            try:
                btn = page.locator(selector)
                if await btn.count() > 0:
                    await btn.first.click()
                    logger.info("Dismissed overlay: %s", selector)
                    await asyncio.sleep(0.5)
            except Exception:
                pass

        # Capture state before clicking
        url_before = page.url
        job_url = url_before  # We're on the job detail page
        context = page.context

        # Store resume info on context so _handle_post_click_flow can access it
        if resume_label and resume_path:
            context._pracuj_resume_label = resume_label
            context._pracuj_resume_path = resume_path
            context._pracuj_resume_needs_sync = resume_needs_sync
            context._pracuj_resume_id = resume_id

        # Listen for new tab (external form)
        new_page_event = asyncio.get_event_loop().create_future()
        def on_page(p):
            if not new_page_event.done():
                new_page_event.set_result(p)
        context.on("page", on_page)

        # Track same-tab transits through external (non-pracuj.pl) domains.
        # Needed to detect erecruiter-style auto-submits that bounce back to dziekujemy.
        _external_transit = []
        def _on_nav(frame):
            try:
                if frame.page is page and frame == page.main_frame:
                    from urllib.parse import urlparse as _up
                    host = (_up(frame.url).hostname or "").lower()
                    if host and not host.endswith("pracuj.pl") and host not in ("", "localhost"):
                        _external_transit.append(host)
            except Exception:
                pass
        page.on("framenavigated", _on_nav)

        # CV is auto-attached via acv=1 URL param when clicking Aplikuj szybko.
        # Do NOT call select_cv() — React Aria switches don't respond to
        # Camoufox clicks, causing 30s timeout on every apply.

        # Click Aplikuj — navigation may happen during click (formularz redirect)
        # which causes Playwright TimeoutError. That's actually success — the click worked.
        apply_locs = page.locator(APPLY_BUTTON_SELECTOR)
        clicked = False
        for i in range(await apply_locs.count()):
            loc = apply_locs.nth(i)
            if await loc.is_visible():
                try:
                    await loc.click(timeout=10000)
                except Exception as click_err:
                    # Navigation during click = click worked, page changed
                    if "navigated" in str(click_err).lower() or "timeout" in str(click_err).lower():
                        logger.info("Aplikuj click caused navigation (expected for formularz): %s", str(click_err)[:80])
                    else:
                        raise
                clicked = True
                logger.info("Clicked Aplikuj button (instance %d)", i)
                break
        if not clicked:
            await page.evaluate("""() => {
                var btn = document.querySelector('[data-test="anchor-apply"]');
                if (btn) btn.click();
            }""")
            logger.info("Clicked Aplikuj via JS fallback")

        # Check for new tab (external form)
        new_page = None
        try:
            new_page = await asyncio.wait_for(asyncio.shield(new_page_event), timeout=3.0)
        except (asyncio.TimeoutError, Exception):
            pass
        finally:
            context.remove_listener("page", on_page)

        if new_page:
            logger.info("External form opened in new tab: %s", new_page.url)
            try:
                await new_page.wait_for_load_state("domcontentloaded", timeout=15000)
                user_id = getattr(page.context, '_pracuj_user_id', None)
                job_desc = getattr(page.context, '_pracuj_job_description', '')
                cv_path_ctx = getattr(page.context, '_pracuj_resume_path', None)
                profile = {}
                if user_id:
                    from app import db as ext_db
                    profile = await ext_db.get_user_profile(user_id) or {}
                    profile = _enrich_profile_with_filter(page, profile)
                # Fall back to onboarding resume if filter had no specific resume selected
                if not cv_path_ctx and profile.get('resume_path'):
                    cv_path_ctx = _resolve_resume_path(profile['resume_path'])
                    logger.info("cv_path (new-tab): using onboarding resume fallback: %s", cv_path_ctx)

                from app.multi_step_handler import handle_multi_step_form
                result = await handle_multi_step_form(
                    page=new_page,
                    user_profile=profile,
                    user_id=user_id,
                    job_description=job_desc,
                    cv_path=cv_path_ctx,
                )
                logger.info(
                    "External form (new tab) result: %d steps, %d filled, submitted=%s",
                    result.get("steps_completed", 0),
                    result.get("total_filled", 0),
                    result.get("submitted", False),
                )
                # Store answers for DB recording
                if result.get("step_summaries"):
                    all_answers = {}
                    for s in result["step_summaries"]:
                        for d in s.get("details", []):
                            if d.get("status") in ("filled", "ok"):
                                if d.get("action") != "click":
                                    val = d.get("value") or "filled"
                                    if d.get("action") == "upload" and "/" in val:
                                        val = val.rsplit("/", 1)[-1]
                                    all_answers[d.get("label") or d.get("selector", "unknown")] = val
                    page.context._pracuj_answers = all_answers

                try:
                    await new_page.close()
                except Exception:
                    pass

                if result.get("submitted") and result.get("total_filled", 0) > 0:
                    page.context._vision_handled = True
                    return True
                if result.get("submitted") and result.get("total_filled", 0) == 0:
                    logger.warning("External form 'submitted' but 0 fields filled — site has no form, marking failed")
                    return False
                if result.get("total_filled", 0) > 0:
                    logger.warning("Vision filled %d fields but form did NOT submit — marking as failed", result.get("total_filled", 0))
                return False
            except Exception:
                logger.exception("Vision pipeline failed for new-tab external form")
                try:
                    await new_page.close()
                except Exception:
                    pass
                return False

        # Wait for page to settle after click
        await page.wait_for_timeout(3000)

        # Handle whatever page we landed on (formularz, kwestionariusz, login, sidebar)
        flow_result = await _handle_post_click_flow(page, url_before)

        # Remove navigation listener
        try:
            page.remove_listener("framenavigated", _on_nav)
        except Exception:
            pass

        if not flow_result:
            logger.warning("Post-click flow returned False — application likely failed")
            return False

        # Wait for any final redirects
        await page.wait_for_timeout(2000)

        # Skip verification for external forms handled by vision pipeline —
        # Pracuj doesn't update 'Aplikuj ponownie' for external applications
        if getattr(context, '_vision_handled', False):
            logger.info("External form handled by vision pipeline — skipping Pracuj verification")
            return True

        # External portal redirected to dziekujemy before vision pipeline could fire.
        # We have NO confirmation the form was actually submitted — return False so it's
        # recorded as FAILED (not falsely as APPLIED).
        if _external_transit and "dziekujemy" in page.url:
            logger.warning(
                "External portal %s redirected to dziekujemy but vision pipeline never ran — marking failed",
                _external_transit[-1],
            )
            return False

        # For native Pracuj forms: verify application was received
        return await _check_applied(page, job_url)

    except Exception:
        logger.exception("Failed to click apply button")
        return False


# ---------------------------------------------------------------------------
# Multi-apply bonus panel (per D-02)
# ---------------------------------------------------------------------------


async def handle_multi_apply_panel(page: Page) -> list[str]:
    """Check for 'Pokaż 5 ofert' multi-apply bonus panel after successful apply.

    Returns list of bonus offer_ids (empty if no panel found).
    Does NOT auto-apply — returns IDs for the run orchestrator to decide.
    """
    try:
        await page.wait_for_timeout(1500)  # Wait for panel to appear

        page_text = (await page.text_content("body") or "")
        if MULTI_APPLY_TEXT not in page_text:
            logger.debug("No multi-apply panel found")
            return []

        logger.info("Multi-apply bonus panel detected")

        # Try to extract bonus job URLs/offer IDs from the panel
        bonus_ids: list[str] = []
        links = await page.query_selector_all('a[href*="oferta,"]')
        for link in links:
            href = await link.get_attribute("href")
            if href:
                match = OFFER_ID_PATTERN.search(href)
                if match:
                    offer_id = match.group(1)
                    bonus_ids.append(offer_id)

        if bonus_ids:
            logger.info("Found %d bonus offers in multi-apply panel: %s", len(bonus_ids), bonus_ids)
        else:
            logger.debug("Multi-apply panel present but could not extract offer IDs")

        return bonus_ids

    except Exception:
        logger.debug("Error checking multi-apply panel", exc_info=True)
        return []


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------


async def apply_to_job(
    browser,  # BrowserEngine
    job: PracujJobListing,
    user_id: str,
    run_id: str,
    keywords: list[str],
    resume_text: str,
    strictness: str,
    user_profile: dict,
    resume_label: Optional[str] = None,
    resume_path: Optional[str] = None,
    resume_needs_sync: bool = True,
    resume_id: Optional[str] = None,
) -> dict:
    """Full Pracuj.pl apply flow: scrape -> score -> verify -> select CV -> submit.

    Returns dict with:
      - status: "applied" | "skipped" | "failed"
      - reason: str (for skipped/failed)
      - score: int (relevance score)
      - bonus_offer_ids: list[str] (from multi-apply panel)
    """
    try:
        page = browser.page

        # Step 1: Scrape job detail page
        job_detail = await scrape_job_detail(page, job)
        # Carry salary brackets from search listing into job_detail and page context
        if job.salary:
            job_detail["salary_brackets"] = job.salary
            page.context._pracuj_salary_brackets = job.salary

        # Step 2: Check relevance
        passes, score, reasoning = await check_relevance(
            job_detail, job.title, keywords, resume_text, strictness, user_profile
        )

        if not passes:
            reason = f"Low relevance (score: {score}/10)"
            logger.info("Skipping '%s' at %s — %s", job.title, job.company, reason)
            await db.record_application_pracuj(
                run_id=run_id,
                job_url=job.job_url,
                job_title=job.title,
                company=job.company,
                status="SKIPPED",
                pracuj_offer_id=job.offer_id,
                failure_reason=reason,
            )
            return {"status": "skipped", "reason": "low_relevance", "score": score}

        # Step 3: Verify pre-filled form data
        form_check = await verify_prefilled_data(page, user_profile, offer_id=job.offer_id)
        if form_check == "already_applied":
            logger.info("Already applied to '%s' — skipping", job.title)
            await db.record_application_pracuj(
                run_id=run_id,
                job_url=job.job_url,
                job_title=job.title,
                company=job.company,
                status="SKIPPED",
                pracuj_offer_id=job.offer_id,
                failure_reason="Already applied",
            )
            return {"status": "skipped", "reason": "already_applied"}
        if not form_check or form_check != True:
            if form_check and form_check != "already_applied":
                pass  # truthy non-bool means ok
            else:
                logger.warning("Apply form not found for '%s' — skipping", job.title)
                return {"status": "failed", "reason": "apply_form_not_found"}

        # Step 4: Submit application
        success = await submit_application(
            page,
            resume_label=resume_label,
            resume_path=resume_path,
            resume_needs_sync=resume_needs_sync,
            resume_id=resume_id,
        )

        if not success:
            logger.warning("Application failed for '%s'", job.title)
            await db.record_application_pracuj(
                run_id=run_id,
                job_url=job.job_url,
                job_title=job.title,
                company=job.company,
                status="FAILED",
                pracuj_offer_id=job.offer_id,
            )
            return {"status": "failed", "reason": "submit_failed"}

        # Step 6: Record successful application in DB
        answers = getattr(page.context, "_pracuj_answers", None)
        # Tag answers with salary brackets if override was used
        salary_brackets = getattr(page.context, "_pracuj_salary_brackets", "")
        if salary_brackets and answers:
            answers["_salary_override"] = salary_brackets
        quest_failed = getattr(page.context, "_pracuj_questionnaire_failed", False)
        await db.record_application_pracuj(
            run_id=run_id,
            job_url=job.job_url,
            job_title=job.title,
            company=job.company,
            status="APPLIED",
            pracuj_offer_id=job.offer_id,
            answers_json=answers,
            failure_reason="Applied (questionnaire unanswered)" if quest_failed else "",
        )
        # Clear flags for next job
        if hasattr(page.context, "_pracuj_answers"):
            del page.context._pracuj_answers
        if hasattr(page.context, "_pracuj_questionnaire_failed"):
            del page.context._pracuj_questionnaire_failed
        logger.info("Applied to '%s' at %s (score: %d/10)", job.title, job.company, score)

        # Step 7: Check for multi-apply bonus panel (per D-02)
        bonus_offer_ids = await handle_multi_apply_panel(page)

        # Step 8: Random delay between applications (per D-04)
        delay = random.uniform(3, 8)
        logger.debug("Post-apply delay: %.1fs", delay)
        await asyncio.sleep(delay)

        return {
            "status": "applied",
            "score": score,
            "bonus_offer_ids": bonus_offer_ids,
        }

    except Exception as e:
        logger.exception("Unhandled error applying to '%s': %s", job.title, e)
        try:
            await db.record_application_pracuj(
                run_id=run_id,
                job_url=job.job_url,
                job_title=job.title,
                company=job.company,
                status="FAILED",
                pracuj_offer_id=job.offer_id,
            )
        except Exception:
            logger.error("Failed to record error application in DB")
        return {"status": "failed", "reason": str(e)}
