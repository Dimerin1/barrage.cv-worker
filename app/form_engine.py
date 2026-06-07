"""
Easy Apply form engine — the core form filler.

Ported from the 300-line answer_questions() in runAiBot.py.
Handles all LinkedIn Easy Apply form input types:
- Select/dropdown (static map → fuzzy match → AI fallback)
- Radio buttons (static map → phrase match → AI)
- Text input (static map → regex patterns → AI)
- Textarea (cover letter, summary, AI)
- Checkbox (auto-check)
- File upload (resume)

Multi-step navigation: fill fields → Next → repeat → Review → Submit
"""

import logging
import os
import shutil
from typing import Optional, Union
from datetime import date

from playwright.async_api import Page, Locator
from app.browser import BrowserEngine
from app.ai_answerer import answer_question
from app.config import settings


# LinkedIn Easy Apply modal selector — covers both old class and new <dialog> element
MODAL_SEL = ":is(.jobs-easy-apply-modal, dialog[open])"

class ResumeUploadError(RuntimeError):
    """Raised when the selected resume cannot be uploaded to LinkedIn.
    This stops the entire run since it will fail for every job."""
    pass

logger = logging.getLogger("worker.form_engine")

# ─── Fuzzy phrase maps (from original applier) ────────

DECLINE_PHRASES = ["Decline", "not wish", "don't wish", "Prefer not", "not want"]
YES_PHRASES = ["Yes", "Agree", "I do", "I have", "I am"]
NO_PHRASES = ["No", "Disagree", "I don't", "I do not", "I am not"]


def _clean_label(label: str) -> str:
    """Clean up scraped label text.
    LinkedIn sometimes doubles label text: 'Are you 18?Are you 18?' 
    because text_content() grabs both visible + visually-hidden spans."""
    if not label:
        return ""
    label = label.strip()
    if not label:
        return label
    # Check if the label is its own text repeated (exact double)
    half = len(label) // 2
    if len(label) > 10 and len(label) % 2 == 0 and label[:half] == label[half:]:
        return label[:half].strip()
    # Also handle near-doubles with slight whitespace differences
    if len(label) > 10:
        for split_point in range(half - 2, half + 3):
            if 0 < split_point < len(label):
                first = label[:split_point].strip()
                second = label[split_point:].strip()
                if first == second:
                    return first
    return label


def _eeoc_answer(value: str | None) -> str:
    """Convert profile EEOC values to standard opt-out labels.
    Profile stores 'Decline', None, or actual values like 'Male'.
    LinkedIn options are typically 'Decline to self-identify' / 'Prefer not to say'."""
    if not value or value.lower() in ("decline", "prefer not to say", "prefer not", "n/a"):
        return "Decline to self identify"
    return value


def build_field_map(profile: dict) -> dict[str, str]:
    """Build the static field→answer mapping from user profile."""
    name = profile.get("name", "")
    name_parts = name.split(" ", 2) if name else [""]
    first_name = name_parts[0] if name_parts else ""
    last_name = name_parts[-1] if len(name_parts) > 1 else first_name

    return {
        # Contact
        "email": profile.get("email", ""),
        "phone": profile.get("phone", ""),
        "mobile": profile.get("phone", ""),
        # Name
        "full name": name,
        "first name": first_name,
        "last name": last_name,
        "middle name": "",
        "signature": name,
        "legal name": name,
        "your name": name,
        # Location
        "city": profile.get("location", ""),
        "location": profile.get("location", ""),
        "address": profile.get("street_address", ""),
        "street": profile.get("street_address", ""),
        "state": profile.get("state", ""),
        "province": profile.get("state", ""),
        "zip": profile.get("zip_code", ""),
        "postal": profile.get("zip_code", ""),
        "country": profile.get("country", ""),
        # Experience
        "experience": str(profile.get("years_experience", "0") or "0"),
        "years": str(profile.get("years_experience", "0") or "0"),
        # Compensation — single desired salary from settings
        "salary": str(profile.get("desired_salary") or ""),
        "compensation": str(profile.get("desired_salary") or ""),
        "ctc": str(profile.get("desired_salary") or ""),
        "pay": str(profile.get("desired_salary") or ""),
        "financial expectations": str(profile.get("desired_salary") or ""),
        "notice": str(profile.get("notice_period", "") or ""),
        "availability": str(profile.get("notice_period", "") or ""),
        # Identity / EEOC — map "Decline" to the standard opt-out labels
        "gender": _eeoc_answer(profile.get("gender")),
        "sex": _eeoc_answer(profile.get("gender")),
        "disability": _eeoc_answer(profile.get("disability_status")),
        "veteran": _eeoc_answer(profile.get("veteran_status")),
        "ethnicity": _eeoc_answer(profile.get("ethnicity")),
        "race": _eeoc_answer(profile.get("ethnicity")),
        "hispanic": _eeoc_answer(profile.get("ethnicity")),
        # Work authorization — read from profile settings
        "citizenship": profile.get("us_citizenship", "Other") or "Other",
        "us citizenship": profile.get("us_citizenship", "Other") or "Other",
        "green card": profile.get("us_work_authorization", "No") or "No",
        "employment eligibility": profile.get("us_work_authorization", "No") or "No",
        "authorized to work in the united states": profile.get("us_work_authorization", "No") or "No",
        "authorized to work in the us": profile.get("us_work_authorization", "No") or "No",
        "authorized to work": profile.get("us_work_authorization", "No") or "No",
        "legally authorized": profile.get("us_work_authorization", "No") or "No",
        "work authorization": profile.get("us_work_authorization", "No") or "No",
        # Sponsorship — read from profile settings
        "sponsorship": profile.get("requires_sponsorship", "No") or "No",
        "visa": profile.get("requires_visa", "No") or "No",
        "require sponsorship": profile.get("requires_sponsorship", "No") or "No",
        "visa sponsorship": profile.get("requires_sponsorship", "No") or "No",
        # Links — all variants
        "linkedin": profile.get("linkedin_url", "") or "",
        "linkedin profile": profile.get("linkedin_url", "") or "",
        "linkedin url": profile.get("linkedin_url", "") or "",
        "linkedin link": profile.get("linkedin_url", "") or "",
        "website": profile.get("website_url", "") or "",
        "personal website": profile.get("website_url", "") or "",
        "website url": profile.get("website_url", "") or "",
        "blog": profile.get("website_url", "") or "",
        "portfolio": profile.get("website_url", "") or "",
        "portfolio url": profile.get("website_url", "") or "",
        "github": profile.get("website_url", "") or "",
        # Professional
        "headline": profile.get("linkedin_headline", "") or "",
        "employer": profile.get("recent_employer", "") or "",
        # Cover letter
        "cover letter": profile.get("cover_letter", "") or "",
        "summary": profile.get("linkedin_headline", "") or "",
        "proficiency": "Professional",
        # Education
        "school": profile.get("school", "N/A") or "N/A",
        "university": profile.get("school", "N/A") or "N/A",
        "degree": profile.get("degree", "N/A") or "N/A",
        "major": profile.get("major", "N/A") or "N/A",
        "field of study": profile.get("major", "N/A") or "N/A",
        "gpa": profile.get("gpa", "N/A") or "N/A",
        # Date
        "today": date.today().strftime("%m/%d/%Y"),
        "date": date.today().strftime("%m/%d/%Y"),
        "today's date": date.today().strftime("%m/%d/%Y"),
        # Residence
        "reside": profile.get("location", "") or "",
        "currently reside": profile.get("location", "") or "",
        # Referral / sourcing
        "referred": "N/A",
        "referral": "N/A",
        "refer": "N/A",
        "hear about": "LinkedIn",
        "how did you find": "LinkedIn",
        "how did you learn": "LinkedIn",
    }


def match_field(label: str, field_map: dict) -> Optional[str]:
    """Find the best matching answer from the field map."""
    if not label:
        return None
    label_lower = label.lower()
    # Direct key match
    for key, value in field_map.items():
        if key in label_lower:
            return value
    return None


def fuzzy_select_option(answer: str, options: list[str]) -> Optional[str]:
    """
    Try to select the right dropdown option with fuzzy matching.
    Uses the same logic as the original applier.
    """
    if not answer:
        return None
    answer_lower = answer.lower().strip()

    # 1. Exact match
    for opt in options:
        if opt.strip().lower() == answer_lower:
            return opt

    # 2. Phrase matching
    phrases = [answer]
    if answer_lower == "decline" or "prefer not" in answer_lower:
        phrases = DECLINE_PHRASES
    elif "yes" in answer_lower:
        phrases = YES_PHRASES
    elif "no" in answer_lower:
        phrases = NO_PHRASES

    for phrase in phrases:
        phrase_lower = phrase.lower()
        for opt in options:
            opt_lower = opt.strip().lower()
            if phrase_lower in opt_lower or opt_lower in phrase_lower:
                return opt

    # 3. Partial word matching
    for opt in options:
        opt_lower = opt.strip().lower()
        if answer_lower in opt_lower or opt_lower in answer_lower:
            return opt

    # 4. Word overlap scoring
    answer_words = set(answer_lower.split())
    best_score = 0
    best_opt = options[0] if options else None
    for opt in options:
        opt_words = set(opt.strip().lower().split())
        overlap = len(answer_words & opt_words)
        if overlap > best_score:
            best_score = overlap
            best_opt = opt

    if best_score > 0:
        return best_opt

    # 5. Last resort: return first option
    return options[0] if options else None


async def fill_form_page(
    browser: BrowserEngine,
    user_id: str,
    profile: dict,
    work_location: str = "",
    job_description: Optional[str] = None,
    answers: dict | None = None,
) -> int:
    """
    Fill all visible form fields on the current Easy Apply modal page.
    Returns the number of fields filled.
    If `answers` dict is provided, records each label→answer pair into it.
    """
    page = browser.page
    field_map = build_field_map(profile)
    filled = 0

    # Get the modal
    modal = page.locator(MODAL_SEL)

    # Get all form elements
    questions = await modal.locator("div[data-test-form-element]").all()

    for question in questions:
        try:
            if await _handle_select(question, field_map, user_id, profile, browser, work_location, job_description, answers):
                filled += 1
                continue
            if await _handle_radio(question, field_map, user_id, profile, browser, page, job_description, answers):
                filled += 1
                continue
            if await _handle_text(question, field_map, user_id, profile, browser, work_location, job_description, answers):
                filled += 1
                continue
            if await _handle_textarea(question, field_map, user_id, profile, browser, job_description, answers):
                filled += 1
                continue
            if await _handle_checkbox(question, browser, page):
                filled += 1
                continue
        except Exception as e:
            logger.warning(f"Error handling form field: {e}")

    # Auto-select today's date if date picker present
    try:
        today_btn = page.locator("button[aria-label*='This is today']")
        if await today_btn.count() > 0:
            await today_btn.click()
            await browser.click_delay()
    except Exception:
        pass

    return filled


async def _handle_select(
    question: Locator,
    field_map: dict,
    user_id: str,
    profile: dict,
    browser: BrowserEngine,
    work_location: str,
    job_description: Optional[str],
    answers: dict | None = None,
) -> bool:
    """Handle <select> dropdown questions."""
    select = question.locator("select")
    select_count = await select.count()
    if select_count == 0:
        return False

    # Date-range fields have multiple selects (Month/Year × From/To) in one element.
    # These are typically pre-filled from LinkedIn profile — skip to avoid strict mode violation.
    if select_count > 1:
        logger.debug(f"Skipping date-range field ({select_count} selects in one element)")
        return True

    # Get label
    label = ""
    try:
        label_el = question.locator("label span")
        if await label_el.count() > 0:
            label = (await label_el.first.text_content() or "").strip()
    except Exception:
        pass

    if not label:
        try:
            label_el = question.locator("label")
            if await label_el.count() > 0:
                label = (await label_el.first.text_content() or "").strip()
        except Exception:
            pass

    label = _clean_label(label)
    label_lower = label.lower()

    # Skip phone country code — leave as-is
    if "phone country code" in label_lower:
        return True

    # Get current selection
    try:
        current = await select.input_value()
    except Exception:
        current = ""

    # Only fill if blank or "Select an option"
    if current and current != "Select an option" and current != "":
        return True

    # Get options
    option_els = await question.locator("select option").all()
    options = []
    for opt_el in option_els:
        text = (await opt_el.text_content() or "").strip()
        if text and text != "Select an option":
            options.append(text)

    # Location-specific handling BEFORE static map (to avoid profile location for "Job location")
    if any(w in label_lower for w in ["location", "city", "state", "country"]):
        if "job location" in label_lower or "work location" in label_lower or "ubicación" in label_lower:
            # "Job location" = where the job IS, not where the user lives
            answer = work_location
        elif "country" in label_lower:
            answer = field_map.get("country", "")
        elif "state" in label_lower:
            answer = field_map.get("state", "")
        elif "city" in label_lower:
            answer = field_map.get("city", "") or work_location
        else:
            answer = work_location
    else:
        # Try static map for non-location fields
        answer = match_field(label, field_map)

    # Default to "Yes" for unknown selects
    if not answer:
        answer = "Yes"

    # Try to select the option
    if options:
        matched = fuzzy_select_option(answer, options)
        if matched:
            await select.select_option(label=matched)
        else:
            # AI fallback
            ai_answer = await answer_question(
                user_id, label, "select", options, profile, job_description
            )
            matched = fuzzy_select_option(ai_answer, options)
            if matched:
                await select.select_option(label=matched)
            else:
                # Last resort: select first non-empty option
                if options:
                    await select.select_option(label=options[0])

    await browser.click_delay()
    # Record the final selected value
    if answers is not None and label:
        try:
            final = await select.evaluate("el => el.options[el.selectedIndex]?.text || ''")
            if final and final != "Select an option":
                answers[label[:120]] = final.strip()[:500]
        except Exception:
            pass
    logger.debug(f"Select '{label}' → answered")
    return True


async def _handle_radio(
    question: Locator,
    field_map: dict,
    user_id: str,
    profile: dict,
    browser: BrowserEngine,
    page: Page,
    job_description: Optional[str],
    answers: dict | None = None,
) -> bool:
    """Handle radio button fieldsets."""
    radio = question.locator('fieldset[data-test-form-builder-radio-button-form-component="true"]')
    if await radio.count() == 0:
        return False

    # Get label
    label = ""
    try:
        label_el = radio.locator("span[data-test-form-builder-radio-button-form-component__title]")
        if await label_el.count() > 0:
            label = (await label_el.first.text_content() or "").strip()
    except Exception:
        pass

    label = _clean_label(label)
    label_lower = label.lower()

    # Get options
    inputs = await radio.locator("input").all()
    option_labels = []
    for inp in inputs:
        input_id = await inp.get_attribute("id")
        if input_id:
            opt_label = radio.locator(f'label[for="{input_id}"]')
            if await opt_label.count() > 0:
                text = (await opt_label.text_content() or "").strip()
                option_labels.append(text)

    # Check if already answered
    already_selected = False
    for inp in inputs:
        try:
            if await inp.is_checked():
                already_selected = True
                break
        except Exception:
            pass

    if already_selected:
        return True

    # Try static map
    answer = match_field(label, field_map)
    # NOTE: No default "Yes" — unknown questions go to AI fallback below

    # Try to click matching option
    clicked = False
    matched = fuzzy_select_option(answer, option_labels) if (answer and option_labels) else None
    if matched:
        try:
            option_label_el = radio.locator(f"label:has-text('{matched}')")
            await option_label_el.click()
            clicked = True
        except Exception:
            pass

    if not clicked and option_labels:
        # AI fallback
        ai_answer = await answer_question(
            user_id, label, "radio", option_labels, profile, job_description
        )
        matched = fuzzy_select_option(ai_answer, option_labels)
        if matched:
            try:
                option_label_el = radio.locator(f"label:has-text('{matched}')")
                await option_label_el.click()
                clicked = True
            except Exception:
                pass

    if not clicked and inputs:
        # Log unanswered radio instead of blindly picking first option
        logger.warning(f"Radio '{label}' — no matching option found, leaving unanswered")

    await browser.click_delay()
    # Record which radio option was selected
    if answers is not None and label:
        for inp in inputs:
            try:
                if await inp.is_checked():
                    inp_id = await inp.get_attribute("id")
                    if inp_id:
                        opt_lbl = radio.locator(f'label[for="{inp_id}"]')
                        if await opt_lbl.count() > 0:
                            val = (await opt_lbl.text_content() or "").strip()
                            if val:
                                answers[label[:120]] = val[:500]
                    break
            except Exception:
                pass
    logger.debug(f"Radio '{label}' → answered")
    return True


async def _handle_text(
    question: Locator,
    field_map: dict,
    user_id: str,
    profile: dict,
    browser: BrowserEngine,
    work_location: str,
    job_description: Optional[str],
    answers: dict | None = None,
) -> bool:
    """Handle text input fields."""
    text_input = question.locator("input[type='text']")
    if await text_input.count() == 0:
        return False

    # Get label
    label = ""
    try:
        label_el = question.locator("label .visually-hidden")
        if await label_el.count() > 0:
            label = (await label_el.first.text_content() or "").strip()
    except Exception:
        pass
    if not label:
        try:
            label_el = question.locator("label")
            if await label_el.count() > 0:
                label = (await label_el.first.text_content() or "").strip()
        except Exception:
            pass
    label = _clean_label(label)

    # Check if already answered
    try:
        current_value = await text_input.input_value()
        if current_value and current_value.strip():
            return True
    except Exception:
        pass

    # Try static map
    answer = match_field(label, field_map)

    # For "how many years" questions, check skills inventory via skill_matcher
    if not answer:
        label_lower = label.lower()
        is_years_question = any(w in label_lower for w in [
            "how many years", "years of experience", "years of work experience",
            "years experience", "how many year",
        ])
        if is_years_question and profile:
            skills_json = profile.get("skills_json")
            if skills_json and isinstance(skills_json, dict):
                from app.skill_matcher import match_skill
                matched_years = match_skill(label, skills_json)
                if matched_years is not None:
                    answer = str(matched_years)
                else:
                    # AI fallback for semantic gaps (e.g. "containerization" → Docker)
                    ai_answer = await answer_question(
                        user_id, label, "text", None, profile, job_description
                    )
                    if ai_answer:
                        answer = ai_answer

        # Salary questions — use profile salary with currency
        is_salary_question = any(w in label_lower for w in [
            "salary", "compensation", "pay rate", "annual salary", "salary requirement",
            "salary expectation", "financial expectation", "desired salary",
        ])
        if not answer and is_salary_question and profile:
            salary = profile.get("desired_salary")
            currency = profile.get("salary_currency", "USD") or "USD"
            if salary:
                answer = f"{salary}"
                logger.info(f"Salary from profile: {currency} {salary}")

    # AI fallback for unknown fields
    if not answer:
        answer = await answer_question(
            user_id, label, "text", None, profile, job_description
        )

    # Fill the field
    if answer:
        # Sanitize numeric fields — strip currency symbols / commas
        label_lower = label.lower()
        if any(w in label_lower for w in ["salary", "compensation", "pay", "ctc", "how many", "years", "months", "gpa"]):
            # Only strip non-numeric chars if the answer IS numeric (e.g. "120,000" → "120000")
            # Don't strip descriptive answers (e.g. "5 years of Azure experience" stays as-is)
            import re
            cleaned = re.sub(r'[^0-9.]', '', answer)
            # Answer is numeric if stripping leaves only digits and original had mostly digits
            digits_ratio = len(cleaned) / max(len(answer.replace(' ', '')), 1)
            if cleaned and digits_ratio > 0.5:
                answer = cleaned

        await text_input.fill(answer)

        # For location fields, handle autocomplete dropdown
        label_lower = label.lower()
        if any(w in label_lower for w in ["city", "location", "address"]):
            import asyncio
            await asyncio.sleep(1.5)
            try:
                await browser.page.keyboard.press("ArrowDown")
                await browser.page.keyboard.press("Enter")
            except Exception:
                pass

    # Record the filled value
    if answers is not None and label:
        try:
            val = await text_input.input_value()
            if val:
                answers[label[:120]] = val.strip()[:500]
        except Exception:
            pass
    await browser.click_delay()
    logger.debug(f"Text '{label}' → answered")
    return True


async def _handle_textarea(
    question: Locator,
    field_map: dict,
    user_id: str,
    profile: dict,
    browser: BrowserEngine,
    job_description: Optional[str],
    answers: dict | None = None,
) -> bool:
    """Handle textarea fields (cover letter, summaries)."""
    textarea = question.locator("textarea")
    if await textarea.count() == 0:
        return False

    # Get label
    label = ""
    try:
        label_el = question.locator("label")
        if await label_el.count() > 0:
            label = (await label_el.first.text_content() or "").strip()
    except Exception:
        pass
    label = _clean_label(label)

    # Check if already answered
    try:
        current_value = await textarea.input_value()
        if current_value and current_value.strip():
            return True
    except Exception:
        pass

    # Try static map
    answer = match_field(label, field_map)

    # AI fallback
    if not answer:
        answer = await answer_question(
            user_id, label, "textarea", None, profile, job_description
        )

    if answer:
        await textarea.fill(answer)

    # Record the filled value
    if answers is not None and label:
        try:
            val = await textarea.input_value()
            if val:
                answers[label[:120]] = val.strip()[:500]
        except Exception:
            pass
    await browser.click_delay()
    logger.debug(f"Textarea '{label}' → answered")
    return True


async def _handle_checkbox(
    question: Locator,
    browser: BrowserEngine,
    page: Page,
) -> bool:
    """Handle checkbox fields — auto-check if unchecked."""
    checkboxes = question.locator("input[type='checkbox']")
    count = await checkboxes.count()
    if count == 0:
        return False

    # Iterate individual checkboxes to avoid strict-mode violation
    for i in range(count):
        cb = checkboxes.nth(i)
        try:
            is_checked = await cb.is_checked()
            if not is_checked:
                # Try clicking the label first (more reliable)
                cb_id = await cb.get_attribute("id")
                if cb_id:
                    label_el = question.locator(f"label[for='{cb_id}']")
                    if await label_el.count() > 0:
                        await label_el.click()
                        continue
                await cb.check()
        except Exception as e:
            logger.warning(f"Checkbox {i+1}/{count} click failed: {e}")

    await browser.click_delay()
    return True


def _prepare_upload_file(resume_path: str, resume_label: str) -> str:
    """Copy resume to /tmp with user's label as filename.
    LinkedIn uses the filename from set_input_files, so we need the label."""
    if not os.path.exists(resume_path):
        raise ResumeUploadError(f"Resume file not found: {resume_path}")
    file_size = os.path.getsize(resume_path)
    if file_size > 2 * 1024 * 1024:
        raise ResumeUploadError(
            f"Resume '{resume_label}' is {file_size/1024/1024:.1f}MB — "
            f"LinkedIn only accepts files under 2MB. Please upload a smaller file."
        )
    ext = os.path.splitext(resume_path)[1] or ".pdf"
    safe_label = "".join(c for c in resume_label if c not in r'\/:*?"<>|').strip()
    if not safe_label:
        safe_label = "Resume"
    import tempfile
    upload_path = os.path.join(tempfile.gettempdir(), f"{safe_label}{ext}")
    shutil.copy2(resume_path, upload_path)
    return upload_path


async def select_or_upload_resume(
    browser: BrowserEngine,
    resume_label: Optional[str],
    resume_path: Optional[str],
    needs_sync: bool = True,
    resume_id: Optional[str] = None,
) -> Union[None, bool, str]:
    """
    Handle LinkedIn's resume picker in Easy Apply.

    Returns:
        None   - not the resume step
        True   - resume selected from picker (no upload needed)
        str    - resume_id of uploaded resume (caller should clear needsSync)
        False  - resume step but failed
    """
    if not resume_label:
        return None

    page = browser.page
    modal = MODAL_SEL

    try:
        # Resume cards can take time to render — retry a few times before giving up
        import asyncio
        cards = page.locator(f'{modal} .jobs-document-upload-redesign-card__container')
        card_count = 0
        has_file_input = False
        
        for attempt in range(3):
            card_count = await cards.count()
            has_file_input = await page.locator(f'{modal} input[type="file"]').count() > 0
            if card_count > 0 or has_file_input:
                break
            # Also check for the resume section header as a hint that cards are loading
            resume_header = await page.locator(f'{modal} h3:text-matches("resume|curriculum|cv", "i"), {modal} [class*="document-upload"]').count()
            if resume_header > 0:
                logger.info(f"Resume section detected but cards not loaded yet (attempt {attempt + 1}/3)")
                await asyncio.sleep(1.0)
            else:
                break  # No resume section at all — not the resume step

        if card_count == 0 and not has_file_input:
            return None  # Not the resume step

        logger.info(f"Resume step: {card_count} cards, file_input={has_file_input}, needsSync={needs_sync}")

        # ── Helper: check for LinkedIn size error ──
        async def _has_size_error() -> bool:
            err = page.locator(f'{modal} .artdeco-inline-feedback--error, {modal} [class*="error"]')
            if await err.count() > 0:
                for i in range(await err.count()):
                    txt = await err.nth(i).text_content(timeout=1000) or ""
                    if "smaller file" in txt.lower() or "2 mb" in txt.lower() or "2mb" in txt.lower():
                        return True
            return False

        # ── Helper: get card info (name, size text, has error) ──
        async def _get_card_info(card_el):
            try:
                name_el = card_el.locator('.jobs-document-upload-redesign-card__file-name')
                name = (await name_el.text_content(timeout=2000) or "").strip()
                # Try to get size info
                size_el = card_el.locator('.jobs-document-upload-redesign-card__file-information, [class*="file-information"], [class*="file-size"]')
                size_text = ""
                if await size_el.count() > 0:
                    size_text = (await size_el.first.text_content(timeout=1000) or "").strip()
                return name, size_text
            except Exception:
                return "", ""

        # ── Expand picker ──
        show_more = page.locator(', '.join([
            f'{modal} button:has-text("Show")', f'{modal} button:has-text("more resume")',
            f'{modal} button:has-text("Pokaż")',       # Polish
            f'{modal} button:has-text("Mostrar")',      # Spanish/Portuguese
            f'{modal} button:has-text("Afficher")',     # French
            f'{modal} button:has-text("Anzeigen")',     # German
            f'{modal} button:has-text("Toon")',         # Dutch
            f'{modal} button:has-text("Mostra")',       # Italian
        ]))
        if await show_more.count() > 0:
            try:
                await show_more.first.click()
                await browser.human_delay(0.5, 1.0)
                card_count = await cards.count()
            except Exception:
                pass

        # Log all available cards
        for i in range(card_count):
            name, size = await _get_card_info(cards.nth(i))
            radio = cards.nth(i).locator('input[type="radio"]')
            is_checked = await radio.is_checked() if await radio.count() > 0 else False
            logger.info(f"  Card[{i}]: '{name}' size='{size}' selected={is_checked}")

        # ── Step 1: Try to match and select existing card ──
        label_lower = resume_label.lower().strip()
        label_no_ext = label_lower.rsplit('.', 1)[0] if '.' in label_lower else label_lower

        for i in range(card_count):
            card = cards.nth(i)
            name, size = await _get_card_info(card)
            name_lower = name.lower()
            name_no_ext = name_lower.rsplit('.', 1)[0] if '.' in name_lower else name_lower

            if label_lower in name_lower or label_no_ext == name_no_ext:
                if not needs_sync:
                    # Found matching card, already synced — select it
                    radio = card.locator('input[type="radio"]')
                    if await radio.count() > 0:
                        if not await radio.is_checked():
                            await card.click()
                            await browser.human_delay(0.5, 1.0)
                        logger.info(f"Resume matched and selected: {name}")
                        # Verify no error after selection
                        if await _has_size_error():
                            logger.warning(f"Resume '{name}' has size error — need to use different resume")
                            break  # Fall through to upload or fallback
                        return True
                else:
                    logger.info(f"'{name}' matches but needsSync=True — will upload fresh")
                    break  # Fall through to upload

        # ── Step 2: Upload via file chooser (proper method) ──
        uploaded = False
        if resume_path:
            upload_file = _prepare_upload_file(resume_path, resume_label)
            logger.info(f"Attempting upload: '{resume_label}' from {upload_file}")

            # Method A: Click "Upload resume" button → intercept file chooser
            upload_btn = page.locator(', '.join([
                f'{modal} button:has-text("Upload resume")',
                f'{modal} button:has-text("upload resume")',
                f'{modal} label:has-text("Upload resume")',
                # Polish
                f'{modal} button:has-text("Prześlij CV")',
                f'{modal} label:has-text("Prześlij CV")',
                # Spanish
                f'{modal} button:has-text("Subir currículum")',
                f'{modal} label:has-text("Subir currículum")',
                # French
                f'{modal} button:has-text("Télécharger un CV")',
                # German
                f'{modal} button:has-text("Lebenslauf hochladen")',
                # Portuguese
                f'{modal} button:has-text("Carregar currículo")',
                # Dutch
                f'{modal} button:has-text("Cv uploaden")',
                # Italian
                f'{modal} button:has-text("Carica curriculum")',
            ]))
            btn_count = await upload_btn.count()
            logger.info(f"Upload button candidates: {btn_count}")
            if btn_count > 0:
                try:
                    async with page.expect_file_chooser(timeout=5000) as fc_info:
                        await upload_btn.first.click()
                    file_chooser = await fc_info.value
                    await file_chooser.set_files(upload_file)
                    await browser.human_delay(3.0, 5.0)
                    logger.info(f"✓ Resume uploaded via file chooser: {resume_label}")
                    uploaded = True
                except Exception as e:
                    logger.warning(f"File chooser upload failed: {e}")

            # Method B: Direct set_input_files (may not work on all LinkedIn variants)
            if not uploaded:
                file_input = page.locator(f'{modal} input[type="file"]').first
                if await file_input.count() > 0:
                    try:
                        await file_input.set_input_files(upload_file, timeout=10000)
                        await browser.human_delay(3.0, 5.0)
                        # Verify card count changed (if not, upload didn't work)
                        new_count = await cards.count()
                        if new_count > card_count:
                            logger.info(f"✓ Resume uploaded via set_input_files: {resume_label} (cards: {card_count}→{new_count})")
                            uploaded = True
                        else:
                            logger.warning(f"set_input_files ran but card count unchanged ({new_count}) — upload likely silent-failed")
                    except Exception as e:
                        logger.warning(f"set_input_files failed: {e}")

        # ── Step 3: After upload, select the newly uploaded card ──
        if uploaded:
            refreshed_count = await cards.count()
            for j in range(refreshed_count):
                rc = cards.nth(j)
                name, _ = await _get_card_info(rc)
                name_lower = name.lower()
                name_no_ext = name_lower.rsplit('.', 1)[0] if '.' in name_lower else name_lower
                if label_lower in name_lower or label_no_ext == name_no_ext:
                    radio = rc.locator('input[type="radio"]')
                    if await radio.count() > 0 and not await radio.is_checked():
                        await rc.click()
                        await browser.human_delay(0.5, 1.0)
                        logger.info(f"Selected uploaded resume: {name}")
                    else:
                        logger.info(f"Uploaded resume already selected: {name}")
                    # Check for errors
                    if not await _has_size_error():
                        return resume_id or True
                    else:
                        logger.warning(f"Uploaded resume still has size error!")
                        uploaded = False  # Fall through to fallback
                    break

        # ── Step 4: Upload failed — stop the entire run ──
        # If we can't upload the user's chosen resume, every job will fail.
        raise ResumeUploadError(
            f"Could not upload resume '{resume_label}' to LinkedIn. "
            f"Please check that the file is under 2MB and try again."
        )

    except ResumeUploadError:
        raise  # Let this propagate to stop the run
    except Exception as e:
        logger.warning(f"Resume selection error: {e}")

    return False


async def handle_follow_company(browser: BrowserEngine, should_follow: bool = False):
    """Toggle the follow company checkbox based on user preference."""
    page = browser.page
    try:
        follow_checkbox = page.locator('#follow-company-checkbox')
        if await follow_checkbox.count() > 0:
            is_checked = await follow_checkbox.is_checked()
            if is_checked != should_follow:
                label = page.locator('label[for="follow-company-checkbox"]')
                await label.click()
    except Exception as e:
        logger.warning(f"Failed to update follow company: {e}")


async def navigate_and_fill(
    browser: BrowserEngine,
    user_id: str,
    profile: dict,
    work_location: str = "",
    job_description: Optional[str] = None,
    resume_path: Optional[str] = None,
    resume_label: Optional[str] = None,
    resume_needs_sync: bool = True,
    resume_id: Optional[str] = None,
) -> tuple[bool, dict]:
    """
    Navigate through all Easy Apply form steps, filling fields at each step.
    Returns (ready, answers) - ready=True if reached review/submit, answers={label: value}.
    """
    page = browser.page
    max_steps = 15
    collected_answers: dict = {}

    for step in range(max_steps):
        filled = await fill_form_page(
            browser, user_id, profile, work_location, job_description, collected_answers
        )
        logger.info(f"Step {step + 1}: Filled {filled} fields")

        # Try selecting/uploading resume if resume picker is present
        if resume_label or resume_path:
            result = await select_or_upload_resume(
                browser, resume_label, resume_path,
                needs_sync=resume_needs_sync,
                resume_id=resume_id,
            )
            if result is not None:
                # We were on the resume step - clear vars
                resume_label = None
                resume_path = None
                if isinstance(result, str):
                    # result is resume_id — uploaded successfully
                    # NOTE: needsSync is cleared in apply.py AFTER successful submission (crash-safe)
                    logger.info(f"Resume uploaded (id={result}) — will clear needsSync after submission")
                elif result is True:
                    logger.info("Resume selected from picker")
                else:
                    logger.warning("Resume step found but selection/upload failed")
            # result is None -> not the resume step, keep vars

        # ── Button detection ──────────────────────────────────────
        # LinkedIn uses many different button labels across Easy Apply variants.
        # Strategy: scan by text content & aria-label, ordered by priority.
        modal = MODAL_SEL

        # REVIEW button variants (means final step before submit)
        review_sels = [
            f'{modal} button:has(span:text-is("Review"))',
            f'{modal} button:has(span:text("Review your application"))',
            f'{modal} button[aria-label*="Review"]',
            # Spanish
            f'{modal} button:has(span:text-is("Revisar"))',
            f'{modal} button:has(span:text("Revisar tu solicitud"))',
            # Portuguese
            f'{modal} button:has(span:text-is("Rever"))',
            # French
            f'{modal} button:has(span:text-is("Vérifier"))',
            # German
            f'{modal} button:has(span:text-is("Überprüfen"))',
            # Polish
            f'{modal} button:has(span:text-is("Sprawdź"))',
            f'{modal} button:has(span:text("Sprawdź swoją aplikację"))',
            # Dutch
            f'{modal} button:has(span:text-is("Controleren"))',
            # Italian
            f'{modal} button:has(span:text-is("Rivedi"))',
            # Swedish
            f'{modal} button:has(span:text-is("Granska"))',
            # Czech
            f'{modal} button:has(span:text-is("Zkontrolovat"))',
            # Romanian
            f'{modal} button:has(span:text-is("Verifică"))',
            # Hungarian
            f'{modal} button:has(span:text-is("Áttekintés"))',
        ]
        found_review = False
        for sel in review_sels:
            btn = page.locator(sel)
            if await btn.count() > 0:
                await btn.first.click()
                await browser.human_delay(1.0, 2.0)
                logger.info("Clicked Review — ready to submit")
                found_review = True
                break
        if found_review:
            return True, collected_answers

        # NEXT / CONTINUE button variants (advance to next step)
        next_sels = [
            f'{modal} button:has(span:text-is("Next"))',
            f'{modal} button:has(span:text-is("Continue"))',
            f'{modal} button:has(span:text("Continue to next step"))',
            f'{modal} button:has(span:text("Save and continue"))',
            f'{modal} button[aria-label*="Continue"]',
            f'{modal} button[aria-label*="Next"]',
            # Spanish
            f'{modal} button:has(span:text-is("Siguiente"))',
            # Portuguese
            f'{modal} button:has(span:text-is("Avançar"))',
            f'{modal} button:has(span:text-is("Próximo"))',
            # French
            f'{modal} button:has(span:text-is("Suivant"))',
            # German
            f'{modal} button:has(span:text-is("Weiter"))',
            # Polish
            f'{modal} button:has(span:text-is("Dalej"))',
            f'{modal} button:has(span:text-is("Kontynuuj"))',
            # Dutch
            f'{modal} button:has(span:text-is("Volgende"))',
            f'{modal} button:has(span:text-is("Doorgaan"))',
            # Italian
            f'{modal} button:has(span:text-is("Avanti"))',
            # Swedish
            f'{modal} button:has(span:text-is("Nästa"))',
            f'{modal} button:has(span:text-is("Fortsätt"))',
            # Czech
            f'{modal} button:has(span:text-is("Další"))',
            # Romanian
            f'{modal} button:has(span:text-is("Următorul"))',
            f'{modal} button:has(span:text-is("Continuă"))',
            # Hungarian
            f'{modal} button:has(span:text-is("Következő"))',
            f'{modal} button:has(span:text-is("Tovább"))',
        ]
        found_next = False
        for sel in next_sels:
            btn = page.locator(sel)
            if await btn.count() > 0:
                await btn.first.click()
                await browser.human_delay(1.0, 2.0)
                logger.info(f"Clicked Next/Continue (step {step + 1})")
                # Check for validation errors that might prevent advancing
                try:
                    errors = page.locator(f'{modal} [data-test-form-element] .artdeco-inline-feedback--error, {modal} .fb-dash-form-element__error-field, {modal} [role="alert"], {modal} .artdeco-inline-feedback')
                    err_count = await errors.count()
                    if err_count > 0:
                        err_texts = []
                        for i in range(min(err_count, 3)):
                            err_texts.append(await errors.nth(i).text_content())
                        logger.warning(f"Validation errors found after Next click: {err_texts}")
                except Exception:
                    pass
                # Log the current step heading to detect if page changed
                try:
                    heading = page.locator(f'{modal} h3, {modal} .jobs-easy-apply-modal__content h3').first
                    if await heading.count() > 0:
                        h_text = (await heading.text_content() or "").strip()
                        logger.info(f"Current step heading: '{h_text}'")
                except Exception:
                    pass
                found_next = True
                break
        if found_next:
            continue

        # SUBMIT button variants (skipped Review step)
        submit_sels = [
            f'{modal} button:has(span:text-is("Submit application"))',
            f'{modal} button:has(span:text("Submit"))',
            f'{modal} button[aria-label*="Submit"]',
            # Spanish
            f'{modal} button:has(span:text("Enviar solicitud"))',
            f'{modal} button:has(span:text("Enviar"))',
            # Polish
            f'{modal} button:has(span:text("Wyślij aplikację"))',
            f'{modal} button:has(span:text("Wyślij"))',
            # French
            f'{modal} button:has(span:text("Envoyer"))',
            # German
            f'{modal} button:has(span:text("Absenden"))',
            # Portuguese
            f'{modal} button:has(span:text("Enviar candidatura"))',
            # Dutch
            f'{modal} button:has(span:text("Indienen"))',
            # Italian
            f'{modal} button:has(span:text("Invia"))',
        ]
        for sel in submit_sels:
            btn = page.locator(sel)
            if await btn.count() > 0:
                logger.info("Already at submit step")
                return True, collected_answers

        # Last resort: scan ALL buttons in modal for any actionable label
        all_buttons = await page.locator(f"{modal} button").all()
        advance_kw = ["next", "continue", "review", "submit", "save", "proceed",
                      "siguiente", "revisar", "enviar", "continuar", "guardar",
                      "avançar", "próximo", "suivant", "weiter",
                      "dalej", "kontynuuj", "sprawdź", "wyślij",
                      "volgende", "doorgaan", "indienen", "controleren",
                      "avanti", "invia", "rivedi", "nästa", "fortsätt",
                      "další", "următorul", "continuă", "következő", "tovább"]
        clicked_fallback = False
        for b in all_buttons:
            try:
                aria = (await b.get_attribute("aria-label") or "").lower()
                txt = (await b.text_content() or "").lower().strip()
                if any(kw in aria or kw in txt for kw in advance_kw):
                    await b.click()
                    await browser.human_delay(1.0, 2.0)
                    logger.info(f"Fallback click on button: '{txt or aria}'")
                    clicked_fallback = True
                    break
            except Exception:
                continue

        if not clicked_fallback:
            # Try the primary button in modal footer (CSS class, language-independent)
            try:
                primary_btn = page.locator(f'{modal} footer button.artdeco-button--primary')
                if await primary_btn.count() > 0:
                    await primary_btn.first.click()
                    await browser.human_delay(1.0, 2.0)
                    logger.info(f"Fallback click on primary footer button")
                    clicked_fallback = True
            except Exception:
                pass

        if not clicked_fallback:
            logger.warning(f"Stuck at step {step + 1} — no buttons found in modal at all")
            await browser.take_screenshot(f"stuck_step_{step + 1}")
            break

    return False, collected_answers


async def submit_application(browser: BrowserEngine) -> bool:
    """Click 'Submit application' and VERIFY it actually went through."""
    page = browser.page

    # Handle follow company toggle (default: unfollow)
    await handle_follow_company(browser, should_follow=False)

    # Click Submit
    try:
        # Try multiple selectors for submit button (LinkedIn varies the text)
        submit_sels = [
            'button:has(span:text("Submit application"))',
            'button:has(span:text("Submit Application"))',
            'button:text-matches("submit application", "i")',
            # Spanish
            'button:has(span:text("Enviar solicitud"))',
            'button:text-matches("enviar solicitud", "i")',
            # Portuguese
            'button:has(span:text("Enviar candidatura"))',
            # French
            'button:has(span:text("Envoyer la candidature"))',
            # German
            'button:has(span:text("Bewerbung absenden"))',
            # Polish
            'button:has(span:text("Wyślij aplikację"))',
            'button:has(span:text("Aplikuj"))',
            # Dutch
            'button:has(span:text("Sollicitatie indienen"))',
            # Italian
            'button:has(span:text("Invia candidatura"))',
            # Swedish
            'button:has(span:text("Skicka ansökan"))',
            # Czech
            'button:has(span:text("Odeslat žádost"))',
            # Romanian
            'button:has(span:text("Trimite candidatura"))',
            # Hungarian
            'button:has(span:text("Jelentkezés elküldése"))',
            # Generic submit / enviar
            'button:has(span:text-matches("submit", "i"))',
            'button:has(span:text-matches("enviar", "i"))',
            'button:has(span:text-matches("wyślij", "i"))',
            'button:has(span:text-matches("invia", "i"))',
            'button:has(span:text-matches("indienen", "i"))',
            'button[aria-label*="Submit"]',
            'button[aria-label*="submit"]',
            'button[data-control-name="submit_unify"]',
            f'{MODAL_SEL} footer button.artdeco-button--primary',
        ]
        submit_btn = None
        for sel in submit_sels:
            btn = page.locator(sel)
            if await btn.count() > 0:
                submit_btn = btn.first
                logger.info(f"Submit button found via: {sel}")
                break

        if submit_btn:
            await submit_btn.click(timeout=5000)
        else:
            # Last resort: find any button with "submit" text
            all_buttons = await page.locator(f'{MODAL_SEL} button').all()
            for b in all_buttons:
                txt = (await b.text_content() or "").strip().lower()
                if "submit" in txt:
                    await b.click(timeout=5000)
                    logger.info(f"Submit button found via text scan: '{txt}'")
                    break
            else:
                logger.error("No submit button found with any selector")
                return False

        # Wait for LinkedIn to process the submission
        await browser.human_delay(2.0, 3.5)

    except Exception as e:
        logger.error(f"Failed to click Submit: {e}")
        return False

    # ── VERIFY submission actually went through ──────────────
    verified = False

    # Signal 1: LinkedIn shows a post-submit success dialog with "Done" button
    try:
        done_sel = ', '.join([
            'button:has(span:text("Done"))', 'button:has-text("Done")',
            # Spanish
            'button:has(span:text("Listo"))', 'button:has-text("Listo")',
            # Portuguese
            'button:has(span:text("Concluído"))', 'button:has-text("Concluído")',
            # French
            'button:has(span:text("Terminé"))', 'button:has-text("Terminé")',
            # German
            'button:has(span:text("Fertig"))', 'button:has-text("Fertig")',
            # Polish
            'button:has(span:text("Gotowe"))', 'button:has-text("Gotowe")',
            # Dutch
            'button:has(span:text("Klaar"))', 'button:has-text("Klaar")',
            # Italian
            'button:has(span:text("Fatto"))', 'button:has-text("Fatto")',
            # Swedish
            'button:has(span:text("Klar"))', 'button:has-text("Klar")',
            # Czech
            'button:has(span:text("Hotovo"))', 'button:has-text("Hotovo")',
            # Romanian
            'button:has(span:text("Gata"))', 'button:has-text("Gata")',
            # Hungarian
            'button:has(span:text("Kész"))', 'button:has-text("Kész")',
        ])
        done_btn = page.locator(done_sel).first
        if await done_btn.count() > 0:
            logger.info("Post-submit verification: 'Done' button found — confirmed submitted")
            await done_btn.click(timeout=3000)
            await browser.human_delay(0.5, 1.0)
            verified = True
    except Exception:
        pass

    # Signal 2: Check for success text (broader matching)
    if not verified:
        try:
            success_patterns = [
                ':text-matches("application.*submitted", "i")',
                ':text-matches("application.*sent", "i")',
                ':text-matches("your application", "i")',
                ':text-matches("successfully", "i")',
                ':text-matches("applied", "i")',
                # Spanish
                ':text-matches("solicitud.*enviada", "i")',
                ':text-matches("tu solicitud", "i")',
                # Portuguese
                ':text-matches("candidatura.*enviada", "i")',
                # French
                ':text-matches("candidature.*envoyée", "i")',
                # German
                ':text-matches("bewerbung.*gesendet", "i")',
                # Polish
                ':text-matches("aplikacja.*wysłana", "i")',
                ':text-matches("twoja aplikacja", "i")',
                ':text-matches("zaaplikowano", "i")',
                # Dutch
                ':text-matches("sollicitatie.*verzonden", "i")',
                # Italian
                ':text-matches("candidatura.*inviata", "i")',
            ]
            for pat in success_patterns:
                try:
                    matches = await page.locator(f'.artdeco-modal {pat}, {MODAL_SEL} {pat}').count()
                    if matches > 0:
                        logger.info(f"Post-submit verification: success text found via '{pat}'")
                        verified = True
                        break
                except Exception:
                    continue
        except Exception:
            pass

    # Signal 3: The Easy Apply modal closed (no longer visible)
    if not verified:
        try:
            modal_visible = await page.locator(MODAL_SEL).count() > 0
            if not modal_visible:
                logger.warning("Post-submit: modal closed — weak signal, NOT counting as verified")
        except Exception:
            pass

    # Signal 4: The submit button is no longer visible (consumed by success state)
    if not verified:
        try:
            submit_still_visible = False
            for sel in submit_sels[:4]:  # Check first few selectors
                if await page.locator(sel).count() > 0:
                    submit_still_visible = True
                    break
            if not submit_still_visible:
                logger.warning("Post-submit: submit button gone — weak signal, NOT counting as verified")
        except Exception:
            pass

    # Signal 5: "Applied" badge on the job card or button changed
    if not verified:
        try:
            applied_badge = await page.locator(', '.join([
                'span:text-matches("applied", "i")',
                'button:has-text("Applied")',
                '.jobs-apply-button--applied',
                # Polish
                'span:text-matches("zaaplikowano", "i")',
                'button:has-text("Zaaplikowano")',
                # Spanish
                'span:text-matches("solicitud enviada", "i")',
                # French
                'span:text-matches("candidature envoyée", "i")',
                # German
                'span:text-matches("beworben", "i")',
                # Dutch
                'span:text-matches("gesolliciteerd", "i")',
                # Italian
                'span:text-matches("candidatura inviata", "i")',
            ])).count()
            if applied_badge > 0:
                logger.info("Post-submit verification: 'Applied' badge found on job card")
                verified = True
        except Exception:
            pass

    # Clean up any remaining overlays
    if verified:
        # Dismiss any leftover modals
        try:
            dismiss_btn = page.locator('button[aria-label="Dismiss"], button.artdeco-modal__dismiss').first
            if await dismiss_btn.count() > 0:
                await dismiss_btn.click(timeout=2000)
        except Exception:
            pass
        try:
            await page.keyboard.press("Escape")
            await browser.human_delay(0.3, 0.5)
        except Exception:
            pass

        logger.info("Application submitted successfully")
        return True
    else:
        # Take a screenshot to see what state the page is in
        try:
            ss_path = await browser.take_screenshot("submit_verification_failed")
            logger.warning(f"Post-submit verification FAILED — screenshot: {ss_path}")
        except Exception:
            logger.warning("Post-submit verification FAILED — no confirmation signals found.")
        # Still clean up
        try:
            await page.keyboard.press("Escape")
            await browser.human_delay(0.3, 0.5)
        except Exception:
            pass
        return False


async def discard_application(browser: BrowserEngine):
    """Discard (close) the current Easy Apply modal."""
    page = browser.page
    try:
        await page.keyboard.press("Escape")
        await browser.human_delay(0.5, 1.0)

        # Click "Discard" in the confirmation dialog
        discard_btn = page.locator(', '.join([
            'button:has(span:text("Discard"))',
            'button:has(span:text("Descartar"))',   # Spanish/Portuguese
            'button:has(span:text("Supprimer"))',    # French
            'button:has(span:text("Verwerfen"))',    # German
            'button:has(span:text("Odrzuć"))',       # Polish
            'button:has(span:text("Verwijderen"))',  # Dutch
            'button:has(span:text("Elimina"))',      # Italian
            'button:has(span:text("Ta bort"))',      # Swedish
            'button:has(span:text("Zahodit"))',      # Czech
            'button:has(span:text("Renunță"))',      # Romanian
            'button:has(span:text("Elvetés"))',      # Hungarian
        ]))
        if await discard_btn.count() > 0:
            await discard_btn.click(timeout=3000)
            await browser.human_delay(0.5, 1.0)
    except Exception as e:
        logger.warning(f"Failed to discard application: {e}")


async def scrape_filled_answers(browser: BrowserEngine) -> dict:
    """
    Scrape all filled form values from the current Easy Apply modal.
    Call this on the review page (after navigate_and_fill) to capture what was submitted.
    Returns {label: value, ...} dict.
    """
    page = browser.page
    answers = {}
    modal = page.locator(MODAL_SEL)

    try:
        # Text and textarea inputs
        for field_sel in ["input[type='text']", "textarea"]:
            fields = await modal.locator(field_sel).all()
            for field in fields:
                try:
                    # Try to get label from associated label element or aria-label
                    label = await field.get_attribute("aria-label") or ""
                    if not label:
                        field_id = await field.get_attribute("id") or ""
                        if field_id:
                            label_el = page.locator(f"label[for='{field_id}']")
                            if await label_el.count() > 0:
                                label = (await label_el.first.text_content() or "").strip()
                    if not label:
                        label = await field.get_attribute("name") or "unknown"

                    value = await field.input_value()
                    if value and label:
                        answers[label.strip()[:80]] = value.strip()[:200]
                except Exception:
                    continue

        # Select dropdowns
        selects = await modal.locator("select").all()
        for sel in selects:
            try:
                label = ""
                sel_id = await sel.get_attribute("id") or ""
                if sel_id:
                    label_el = page.locator(f"label[for='{sel_id}']")
                    if await label_el.count() > 0:
                        label = (await label_el.first.text_content() or "").strip()
                if not label:
                    label = await sel.get_attribute("aria-label") or "dropdown"

                # Get selected option text
                value = await sel.evaluate("el => el.options[el.selectedIndex]?.text || ''")
                if value and value != "Select an option":
                    answers[label.strip()[:80]] = value.strip()[:200]
            except Exception:
                continue

        # Checked radio buttons
        radios = await modal.locator("input[type='radio']:checked").all()
        for radio in radios:
            try:
                name = await radio.get_attribute("name") or ""
                # Find the fieldset legend or label
                parent = radio.locator("xpath=ancestor::fieldset")
                label = ""
                if await parent.count() > 0:
                    legend = parent.locator("legend")
                    if await legend.count() > 0:
                        label = (await legend.first.text_content() or "").strip()
                if not label:
                    label = name or "radio"

                # Get the label of the checked option
                radio_id = await radio.get_attribute("id") or ""
                value = ""
                if radio_id:
                    val_label = page.locator(f"label[for='{radio_id}']")
                    if await val_label.count() > 0:
                        value = (await val_label.first.text_content() or "").strip()
                if value:
                    answers[label.strip()[:80]] = value.strip()[:200]
            except Exception:
                continue

    except Exception as e:
        logger.warning(f"Failed to scrape form answers: {e}")

    return answers
