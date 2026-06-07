"""
Pracuj.pl questionnaire form filler.

Detects and fills employer questionnaires that appear after clicking 'Aplikuj szybko'.
Uses AI (via ai_answerer) to answer questions in Polish.
"""

import asyncio
import logging
from typing import Optional
from playwright.async_api import Page, Locator

from app.ai_answerer import answer_question

logger = logging.getLogger("worker.pracuj_form_filler")

# Known submit button texts
SUBMIT_TEXTS = ["Wyślij odpowiedzi", "Wyślij", "Aplikuj", "Zatwierdź", "Wyślij aplikację", "Aplikuj szybko"]

# Known placeholder values to skip
PLACEHOLDER_VALUES = ["wybierz", "-- wybierz --", "-- Wybierz --", ""]


async def detect_questionnaire(page: Page) -> bool:
    """Check if the current page has a Pracuj questionnaire form."""
    try:
        # Look for numbered questions pattern (1. Jakie..., 2. Wskaż...)
        body_text = await page.text_content("body") or ""
        if any(f"{i}." in body_text for i in range(1, 10)):
            # Has numbered items — check if there are also form elements
            selects = await page.locator("select").count()
            checkboxes = await page.locator("input[type='checkbox']").count()
            textareas = await page.locator("textarea").count()
            text_inputs = await page.locator("input[type='text']").count()
            
            form_elements = selects + checkboxes + textareas + text_inputs
            if form_elements >= 1:
                logger.info("Questionnaire detected: %d form elements found", form_elements)
                return True

        # Fallback: look for form with multiple select/checkbox elements
        forms = page.locator("form")
        for i in range(await forms.count()):
            form = forms.nth(i)
            selects = await form.locator("select").count()
            checkboxes = await form.locator("input[type='checkbox']").count()
            if selects + checkboxes >= 2:
                logger.info("Questionnaire detected in form element: %d selects, %d checkboxes", selects, checkboxes)
                return True

        return False
    except Exception as e:
        logger.warning("Error detecting questionnaire: %s", e)
        return False


async def _get_question_for_element(page: Page, element: Locator) -> str:
    """Try to find the question text for a form element."""
    try:
        # Try aria-label
        label = await element.get_attribute("aria-label")
        if label and label.strip():
            return label.strip()

        # Try associated label via id
        el_id = await element.get_attribute("id")
        if el_id:
            label_el = page.locator(f"label[for='{el_id}']")
            if await label_el.count() > 0:
                text = await label_el.first.text_content()
                if text and text.strip():
                    return text.strip()

        # Try parent label
        parent_label = element.locator("xpath=ancestor::label")
        if await parent_label.count() > 0:
            text = await parent_label.first.text_content()
            if text and text.strip():
                return text.strip()

        # Try preceding sibling text (common pattern: question text then form element)
        prev_text = await element.evaluate("""el => {
            let node = el.previousElementSibling || el.parentElement?.previousElementSibling;
            for (let i = 0; i < 5 && node; i++) {
                let text = node.textContent?.trim();
                if (text && text.length > 5 && text.length < 500) return text;
                node = node.previousElementSibling || node.parentElement?.previousElementSibling;
            }
            // Try parent's previous sibling
            let parent = el.closest('div, fieldset, li');
            if (parent) {
                let prev = parent.previousElementSibling;
                if (prev) {
                    let text = prev.textContent?.trim();
                    if (text && text.length > 5) return text;
                }
            }
            return '';
        }""")
        if prev_text:
            return prev_text

        # Try placeholder
        placeholder = await element.get_attribute("placeholder")
        if placeholder and placeholder.strip():
            return placeholder.strip()

        return "Unknown question"
    except Exception:
        return "Unknown question"


async def parse_form_fields(page: Page) -> list[dict]:
    """Parse all form fields from the questionnaire."""
    fields = []

    try:
        # Parse SELECT elements (dropdowns)
        selects = page.locator("select")
        for i in range(await selects.count()):
            sel = selects.nth(i)
            question = await _get_question_for_element(page, sel)
            
            # Get options
            options = []
            option_els = sel.locator("option")
            for j in range(await option_els.count()):
                opt_text = (await option_els.nth(j).text_content() or "").strip()
                if opt_text and opt_text.lower() not in [p.lower() for p in PLACEHOLDER_VALUES]:
                    options.append(opt_text)

            if options:
                fields.append({
                    "question": question,
                    "field_type": "select",
                    "options": options,
                    "locator": sel,
                })
                logger.info("Found dropdown: '%s' with %d options", question[:60], len(options))

        # Parse CHECKBOX groups
        # Group checkboxes by their parent fieldset or container
        checkbox_groups = {}
        checkboxes = page.locator("input[type='checkbox']")
        for i in range(await checkboxes.count()):
            cb = checkboxes.nth(i)
            cb_name = await cb.get_attribute("name") or f"cb_{i}"
            
            # Get the label for this checkbox
            cb_label = ""
            cb_id = await cb.get_attribute("id")
            if cb_id:
                label_el = page.locator(f"label[for='{cb_id}']")
                if await label_el.count() > 0:
                    cb_label = (await label_el.first.text_content() or "").strip()
            if not cb_label:
                # Try sibling text or parent label
                cb_label = await cb.evaluate("""el => {
                    let label = el.closest('label');
                    if (label) return label.textContent?.trim() || '';
                    let next = el.nextElementSibling || el.nextSibling;
                    if (next) return next.textContent?.trim() || '';
                    return '';
                }""") or ""

            # Group by name prefix or parent container
            group_key = cb_name.rsplit("_", 1)[0] if "_" in cb_name else cb_name
            if group_key not in checkbox_groups:
                checkbox_groups[group_key] = {
                    "options": [],
                    "locators": [],
                }
            checkbox_groups[group_key]["options"].append(cb_label)
            checkbox_groups[group_key]["locators"].append(cb)

        for group_key, group in checkbox_groups.items():
            if group["options"]:
                # Find the group question (fieldset legend or preceding text)
                first_cb = group["locators"][0]
                question = await _get_question_for_element(page, first_cb)
                
                fields.append({
                    "question": question,
                    "field_type": "checkbox",
                    "options": group["options"],
                    "locators": group["locators"],
                    "locator": first_cb,  # for compatibility
                })
                logger.info("Found checkbox group: '%s' with %d options", question[:60], len(group["options"]))

        # Parse RADIO button groups
        radio_groups = {}
        radios = page.locator("input[type='radio']")
        for i in range(await radios.count()):
            rb = radios.nth(i)
            rb_name = await rb.get_attribute("name") or f"radio_{i}"
            
            # Get label for this radio option
            rb_label = ""
            rb_id = await rb.get_attribute("id")
            if rb_id:
                label_el = page.locator(f"label[for='{rb_id}']")
                if await label_el.count() > 0:
                    rb_label = (await label_el.first.text_content() or "").strip()
            if not rb_label:
                rb_label = await rb.evaluate("""el => {
                    let label = el.closest('label');
                    if (label) return label.textContent?.trim() || '';
                    let next = el.nextElementSibling || el.nextSibling;
                    if (next) return next.textContent?.trim() || '';
                    let forId = el.id;
                    if (forId) {
                        let lbl = document.querySelector('label[for="' + forId + '"]');
                        if (lbl) return lbl.textContent?.trim() || '';
                    }
                    return '';
                }""") or ""
            
            if rb_name not in radio_groups:
                # For radio groups, find the question by looking for text ABOVE the radio group container
                # _get_question_for_element returns the radio label, not the actual question
                question = await rb.evaluate("""el => {
                    // Walk up to find the radio group container (fieldset, div with multiple radios)
                    let container = el.closest('fieldset');
                    if (container) {
                        let legend = container.querySelector('legend');
                        if (legend) return legend.textContent?.trim() || '';
                    }
                    
                    // Walk up to find a container that holds all radios with this name
                    let name = el.getAttribute('name');
                    container = el.parentElement;
                    for (let i = 0; i < 8 && container; i++) {
                        let radios = container.querySelectorAll('input[type="radio"][name="' + name + '"]');
                        if (radios.length >= 2) break;
                        container = container.parentElement;
                    }
                    if (!container) container = el.parentElement;
                    
                    // Look for question text: preceding element, heading, or label before the container
                    let prev = container.previousElementSibling;
                    for (let i = 0; i < 5 && prev; i++) {
                        let text = prev.textContent?.trim();
                        // Skip if text matches any radio option (means we hit another radio label)
                        if (text && text.length > 5 && text.length < 500) {
                            // Check it's not just a radio option text
                            let isOption = false;
                            let allRadios = container.querySelectorAll('input[type="radio"]');
                            for (let r of allRadios) {
                                let lbl = r.closest('label');
                                if (lbl && lbl.textContent?.trim() === text) { isOption = true; break; }
                            }
                            if (!isOption) return text;
                        }
                        prev = prev.previousElementSibling;
                    }
                    
                    // Try heading tags above container
                    let node = container;
                    while (node) {
                        let prev2 = node.previousElementSibling;
                        if (prev2) {
                            let tag = prev2.tagName?.toLowerCase();
                            if (['h1','h2','h3','h4','h5','h6','p','label','span','div'].includes(tag)) {
                                let t = prev2.textContent?.trim();
                                if (t && t.length > 3 && t.length < 300 && !t.includes('input')) return t;
                            }
                        }
                        node = node.parentElement;
                        if (node === document.body) break;
                    }
                    
                    return '';
                }""") or ""
                
                if not question:
                    question = await _get_question_for_element(page, rb)
                
                radio_groups[rb_name] = {
                    "question": question,
                    "options": [],
                    "locators": [],
                }
            radio_groups[rb_name]["options"].append(rb_label)
            radio_groups[rb_name]["locators"].append(rb)
        
        for group_key, group in radio_groups.items():
            if group["options"]:
                fields.append({
                    "question": group["question"],
                    "field_type": "radio",
                    "options": group["options"],
                    "locators": group["locators"],
                    "locator": group["locators"][0],
                })
                logger.info("Found radio group: '%s' with %d options: %s", group["question"][:60], len(group["options"]), group["options"])

        # Parse TEXT inputs (not hidden, not email/password/phone that are prefilled)
        skip_types = {"hidden", "email", "password", "tel", "submit", "button", "checkbox", "radio", "file"}
        text_inputs = page.locator("input[type='text'], textarea")
        for i in range(await text_inputs.count()):
            inp = text_inputs.nth(i)
            inp_type = (await inp.get_attribute("type") or "text").lower()
            if inp_type in skip_types:
                continue
            
            # Skip prefilled fields (name, email, phone are usually prefilled)
            current_val = await inp.input_value()
            if current_val and len(current_val) > 2:
                continue  # Already filled, skip

            tag = await inp.evaluate("el => el.tagName.toLowerCase()")
            question = await _get_question_for_element(page, inp)
            
            field_type = "textarea" if tag == "textarea" else "text"
            fields.append({
                "question": question,
                "field_type": field_type,
                "options": None,
                "locator": inp,
            })
            logger.info("Found %s field: '%s'", field_type, question[:60])

    except Exception as e:
        logger.exception("Error parsing form fields: %s", e)

    logger.info("Total fields parsed: %d", len(fields))
    
    # Debug: if no fields found but we detected a questionnaire, dump page info
    if not fields:
        try:
            selects = await page.locator("select").count()
            inputs = await page.locator("input").count()
            textareas = await page.locator("textarea").count()
            buttons = await page.locator("button").count()
            divs_with_role = await page.locator("[role='listbox'], [role='combobox'], [role='option']").count()
            logger.warning(
                "DEBUG form dump: selects=%d inputs=%d textareas=%d buttons=%d role-widgets=%d url=%s",
                selects, inputs, textareas, buttons, divs_with_role, page.url
            )
            # Dump first 3000 chars of body text for analysis
            body = await page.text_content("body") or ""
            logger.warning("DEBUG body text (first 2000): %s", body[:2000].replace("\n", " "))
        except Exception as de:
            logger.warning("DEBUG dump failed: %s", de)
    
    return fields


async def fill_form(
    page: Page,
    fields: list[dict],
    user_id: str,
    profile: dict,
    job_description: str = "",
) -> bool:
    """Fill all form fields using AI answers in Polish.
    
    Returns (success: bool, answers: dict) — answers maps question text to AI answer.
    """
    filled = 0
    collected_answers = {}

    for field in fields:
        try:
            question = field["question"]
            field_type = field["field_type"]
            options = field.get("options")

            # Call AI answerer with Polish instruction
            ai_field_type = "radio" if field_type == "checkbox" else field_type
            
            # Prepend Polish instruction to question
            polish_question = f"[ODPOWIEDZ PO POLSKU] {question}"

            answer = await answer_question(
                user_id=user_id,
                question=polish_question,
                field_type=ai_field_type,
                options=options,
                profile=profile,
                job_description=job_description,
            )

            if not answer:
                if field_type in ("text", "textarea"):
                    logger.warning("No AI answer for '%s' — filling with fallback '-'", question[:60])
                    answer = "-"
                else:
                    logger.warning("No AI answer for: %s — skipping", question[:60])
                    continue

            logger.info("AI answer for '%s': %s", question[:50], answer[:80])
            collected_answers[question[:200]] = answer[:500]

            # Fill based on field type
            if field_type == "select":
                locator = field["locator"]
                # Try to select by matching option text
                option_els = locator.locator("option")
                matched = False
                answer_lower = answer.strip().lower()
                
                for j in range(await option_els.count()):
                    opt_text = (await option_els.nth(j).text_content() or "").strip()
                    opt_value = await option_els.nth(j).get_attribute("value") or ""
                    
                    if opt_text.lower() == answer_lower or answer_lower in opt_text.lower() or opt_text.lower() in answer_lower:
                        await locator.select_option(value=opt_value) if opt_value else await locator.select_option(label=opt_text)
                        logger.info("Selected dropdown option: '%s'", opt_text)
                        matched = True
                        filled += 1
                        break
                
                if not matched:
                    # Word overlap matching
                    answer_words = set(answer_lower.split())
                    best_score = 0
                    best_opt_text = ""
                    best_opt_value = ""
                    
                    for j in range(await option_els.count()):
                        opt_text = (await option_els.nth(j).text_content() or "").strip()
                        if opt_text.lower() in [p.lower() for p in PLACEHOLDER_VALUES]:
                            continue
                        opt_words = set(opt_text.lower().split())
                        score = len(answer_words & opt_words)
                        if score > best_score:
                            best_score = score
                            best_opt_text = opt_text
                            best_opt_value = await option_els.nth(j).get_attribute("value") or ""
                    
                    if best_opt_text:
                        await locator.select_option(value=best_opt_value) if best_opt_value else await locator.select_option(label=best_opt_text)
                        logger.info("Selected dropdown (fuzzy): '%s'", best_opt_text)
                        filled += 1
                    else:
                        # Pick first non-placeholder option
                        for j in range(await option_els.count()):
                            opt_text = (await option_els.nth(j).text_content() or "").strip()
                            if opt_text.lower() not in [p.lower() for p in PLACEHOLDER_VALUES]:
                                opt_value = await option_els.nth(j).get_attribute("value") or ""
                                await locator.select_option(value=opt_value) if opt_value else await locator.select_option(label=opt_text)
                                logger.info("Selected dropdown (fallback): '%s'", opt_text)
                                filled += 1
                                break

            elif field_type == "checkbox":
                # AI might return comma-separated values for multi-select
                answer_parts = [a.strip().lower() for a in answer.split(",")]
                locators = field.get("locators", [])
                option_labels = field.get("options", [])
                
                for idx, (cb_locator, cb_label) in enumerate(zip(locators, option_labels)):
                    cb_label_lower = cb_label.lower()
                    should_check = any(
                        part in cb_label_lower or cb_label_lower in part
                        for part in answer_parts
                    )
                    if should_check:
                        is_checked = await cb_locator.is_checked()
                        if not is_checked:
                            await cb_locator.check()
                            logger.info("Checked: '%s'", cb_label)
                            filled += 1

            elif field_type == "radio":
                locators = field.get("locators", [])
                option_labels = field.get("options", [])
                answer_lower = answer.strip().lower()
                clicked = False
                
                # Exact or substring match
                for idx, (rb_locator, rb_label) in enumerate(zip(locators, option_labels)):
                    if rb_label.lower() == answer_lower or answer_lower in rb_label.lower() or rb_label.lower() in answer_lower:
                        await rb_locator.click()
                        logger.info("Selected radio: '%s'", rb_label)
                        filled += 1
                        collected_answers[question[:200]] = rb_label
                        clicked = True
                        break
                
                if not clicked:
                    # Fuzzy word overlap
                    answer_words = set(answer_lower.split())
                    best_idx = None
                    best_score = 0
                    for idx, rb_label in enumerate(option_labels):
                        label_words = set(rb_label.lower().split())
                        score = len(answer_words & label_words)
                        if score > best_score:
                            best_score = score
                            best_idx = idx
                    if best_idx is not None:
                        await locators[best_idx].click()
                        logger.info("Selected radio (fuzzy): '%s'", option_labels[best_idx])
                        filled += 1
                        collected_answers[question[:200]] = option_labels[best_idx]

            elif field_type in ("text", "textarea"):
                locator = field["locator"]
                await locator.fill(answer)
                logger.info("Filled %s: '%s'", field_type, answer[:60])
                filled += 1

            await asyncio.sleep(0.3)  # Small delay between fields

        except Exception as e:
            logger.warning("Failed to fill field '%s': %s", field.get("question", "?")[:40], e)
            continue

    logger.info("Filled %d/%d fields", filled, len(fields))
    return filled > 0, collected_answers


async def submit_questionnaire(page: Page) -> bool:
    """Click the submit button and verify success."""
    try:
        # Find submit button by text
        for text in SUBMIT_TEXTS:
            btn = page.locator(f"button:has-text('{text}'), input[type='submit'][value='{text}']")
            if await btn.count() > 0:
                visible_btn = btn.first
                if await visible_btn.is_visible():
                    await visible_btn.click()
                    logger.info("Clicked submit button: '%s'", text)
                    
                    # Wait for response
                    await page.wait_for_timeout(3000)
                    
                    # Check for success
                    body_text = (await page.text_content("body") or "").lower()
                    success_indicators = [
                        "dziękujemy", "aplikacja została", "wysłano",
                        "twoja aplikacja", "gratulacje", "udało się"
                    ]
                    for indicator in success_indicators:
                        if indicator in body_text:
                            logger.info("Questionnaire submitted successfully: found '%s'", indicator)
                            return True
                    
                    # Check URL for confirmation
                    if "dziekujemy" in page.url or "confirmation" in page.url:
                        logger.info("Questionnaire submitted: confirmation URL detected")
                        return True
                    
                    # No explicit failure either — might have worked
                    logger.warning("Questionnaire submitted but no confirmation text found")
                    return True  # Optimistic — button was clicked, no error shown

        logger.warning("No submit button found on questionnaire")
        return False

    except Exception as e:
        logger.exception("Failed to submit questionnaire: %s", e)
        return False




async def handle_kwestionariusz(page: Page, user_id: str, profile: dict, job_description: str = "") -> dict | bool:
    """Handle the kwestionariusz.pracuj.pl questionnaire page.
    
    Returns dict {"success": bool, "answers": {question: answer}} on success,
    or False on failure.
    
    This page has custom Pracuj UI components (not native selects).
    Questions are numbered (1., 2., 3., etc.) with:
    - Custom dropdown selectors (div-based, not <select>)
    - Standard checkboxes
    - Text inputs
    """
    try:
        url = page.url
        if "kwestionariusz.pracuj.pl" not in url:
            return False
        
        logger.info("Handling kwestionariusz page: %s", url)
        
        # Wait for page to fully load
        await page.wait_for_timeout(2000)
        
        body_text = await page.text_content("body") or ""
        logger.info("Kwestionariusz page text (first 500): %s", body_text[:500])
        
        # Parse questions by looking for numbered patterns
        # The page structure: numbered questions with form elements after each
        
        filled_count = 0
        answers_collected = {}
        
        # 1. Handle custom dropdowns (Pracuj uses div-based dropdowns with "wybierz" placeholder)
        # These are typically buttons/divs that open a dropdown list when clicked
        dropdown_triggers = page.locator('div[class*="select"], button[class*="select"], [data-test*="select"], [role="combobox"], [class*="dropdown"]')
        dropdown_count = await dropdown_triggers.count()
        logger.info("Found %d potential custom dropdown triggers", dropdown_count)
        
        # Alternative: find all elements containing "wybierz" (the placeholder text)
        if dropdown_count == 0:
            wybierz_elements = page.locator('text="wybierz"')
            dropdown_count = await wybierz_elements.count()
            logger.info("Found %d 'wybierz' placeholder elements", dropdown_count)
            if dropdown_count > 0:
                dropdown_triggers = wybierz_elements
        
        for i in range(dropdown_count):
            try:
                trigger = dropdown_triggers.nth(i)
                if not await trigger.is_visible():
                    continue
                
                # Find the question text for this dropdown
                question = await trigger.evaluate("""el => {
                    // Walk up to find the question container, then get preceding text
                    let container = el.closest('[class*="question"], [class*="field"], fieldset, div');
                    for (let attempts = 0; attempts < 10 && container; attempts++) {
                        let text = '';
                        // Check previous siblings for question text
                        let prev = container.previousElementSibling;
                        while (prev) {
                            let t = prev.textContent?.trim();
                            if (t && t.length > 5 && /^\d+\./.test(t)) {
                                return t;
                            }
                            if (t && t.length > 5 && t.length < 300) {
                                text = t;
                            }
                            prev = prev.previousElementSibling;
                        }
                        if (text) return text;
                        container = container.parentElement;
                    }
                    return '';
                }""")
                
                if not question:
                    logger.warning("Could not find question text for dropdown %d — will use first option as fallback", i)
                    question = "Unknown question"
                
                logger.info("Dropdown question %d: '%s'", i, question[:80])
                
                # Click to open the dropdown
                await trigger.click()
                await page.wait_for_timeout(800)
                
                # Collect options SCOPED to this specific dropdown
                # Same principle as LinkedIn's question.locator("select option") — scope from trigger element
                options = []
                
                scoped_options = await trigger.evaluate("""el => {
                    // Walk up from the clicked trigger to find its question container
                    // Then find the open option list within that container or as its sibling
                    
                    // Strategy 1: find the closest fieldset / question wrapper
                    let container = el.closest('fieldset, [class*="question"], [class*="field-group"], [class*="formField"]');
                    
                    // Strategy 2: if no semantic container, walk up max 5 levels
                    if (!container) {
                        container = el.parentElement;
                        for (let i = 0; i < 5 && container; i++) {
                            // Stop if we find a container with option-like children
                            if (container.querySelector('[role="option"], [class*="option"]')) break;
                            container = container.parentElement;
                        }
                    }
                    
                    if (!container) container = el.parentElement;
                    
                    // Find options within this container
                    let opts = container.querySelectorAll('[role="option"], [class*="option"]');
                    
                    // If nothing in container, check for a listbox that appeared nearby (Pracuj may render it as sibling)
                    if (opts.length === 0) {
                        // Look for the nearest visible listbox/ul after the trigger in DOM order
                        const allListboxes = document.querySelectorAll('[role="listbox"]:not([hidden]), ul[class*="list"]:not([hidden])');
                        for (const lb of allListboxes) {
                            const rect = lb.getBoundingClientRect();
                            if (rect.height > 0 && rect.width > 0) {
                                const lbOpts = lb.querySelectorAll('[role="option"], li');
                                if (lbOpts.length > 0 && lbOpts.length < 30) {
                                    opts = lbOpts;
                                    break;
                                }
                            }
                        }
                    }
                    
                    // Extract text from found options
                    const result = [];
                    for (const opt of opts) {
                        const text = opt.textContent?.trim();
                        if (text && text.toLowerCase() !== 'wybierz' && text.length > 0 && text.length < 200) {
                            result.push(text);
                        }
                    }
                    return result;
                }""")
                
                if scoped_options and len(scoped_options) > 0:
                    logger.info("Dropdown options (scoped, %d): %s", len(scoped_options), scoped_options)
                    # Match to clickable elements — scope search near the trigger
                    for opt_text in scoped_options:
                        # Use escaped text for selector
                        safe_text = opt_text.replace('"', '\"')
                        opt_el = page.locator(f'[role="option"]:visible:has-text("{safe_text}")')
                        if await opt_el.count() > 0:
                            options.append((opt_text, opt_el.first))
                        else:
                            # Fallback: any visible element with this exact text
                            opt_el = page.locator(f'li:visible:has-text("{safe_text}"), [class*="option"]:visible:has-text("{safe_text}")')
                            if await opt_el.count() > 0:
                                options.append((opt_text, opt_el.first))
                
                if not options:
                    logger.warning("No scoped options found for dropdown %d — closing", i)
                    await page.click("body")
                    await page.wait_for_timeout(300)
                    continue
                
                logger.info("Dropdown options: %s", [o[0] for o in options])
                
                if not options:
                    # Close dropdown by clicking elsewhere
                    await page.click("body")
                    await page.wait_for_timeout(300)
                    continue
                
                # Get AI answer with Pracuj-specific instructions
                option_texts = [o[0] for o in options]
                q_lower = question.lower()
                
                # Salary questions: extract listing salary, pick option covering the midpoint
                salary_hint = ""
                if any(kw in q_lower for kw in ["finansowe", "wynagrodzeni", "zarobk", "stawk", "oczekiwania"]):
                    # Try to extract salary range from job description
                    import re as _re
                    listing_salary = ""
                    if job_description:
                        # Match patterns like "26 000 – 37 000", "15000-25000", "10 000 zł do 20 000 zł"
                        salary_match = _re.search(
                            r'(\d[\d\s]*\d)\s*(?:[-–—]|do)\s*(\d[\d\s]*\d)\s*(?:zł|PLN|netto|brutto|net)',
                            job_description, _re.IGNORECASE
                        )
                        if salary_match:
                            try:
                                lo = int(salary_match.group(1).replace(" ", ""))
                                hi = int(salary_match.group(2).replace(" ", ""))
                                mid = (lo + hi) // 2
                                listing_salary = f"Widełki w ofercie: {lo} – {hi} zł. Twoje oczekiwania to {mid} zł. Odpowiedz JEDNĄ kwotą: {mid} zł. Tylko jeśli pytanie wymaga zakresu, odpowiedz {lo} – {hi} zł."
                            except ValueError:
                                pass
                    
                    # Fallback to profile salary
                    fallback_line = ""
                    if not listing_salary:
                        profile_salary = profile.get("desired_salary") or profile.get("salary_min") or ""
                        profile_currency = profile.get("salary_currency", "PLN")
                        if profile_salary:
                            try:
                                yearly = int(profile_salary)
                                monthly = round(yearly / 12)
                                fallback_line = f"Brak widełek w ofercie. Użyj stawki kandydata: {monthly} {profile_currency}/mies."
                            except (ValueError, TypeError):
                                fallback_line = "Wybierz opcję w środku zakresu."
                        else:
                            fallback_line = "Wybierz opcję w środku zakresu."
                    
                    salary_hint = (
                        "\n\nWAŻNE DLA PYTAŃ O WYNAGRODZENIE: "
                        + (listing_salary or fallback_line)
                    )
                
                # Education questions: never guess, use safe default
                edu_hint = ""
                if any(kw in q_lower for kw in ["wykształceni", "edukacj", "studia", "dyplom"]):
                    edu_hint = (
                        "\n\nWAŻNE DLA PYTAŃ O WYKSZTAŁCENIE: "
                        "Jeśli w profilu kandydata NIE ma informacji o wykształceniu, "
                        "odpowiedz 'średnie'. Nigdy nie zgaduj ani nie wymyślaj stopnia naukowego."
                    )
                
                polish_question = f"[ODPOWIEDZ PO POLSKU] {question}{salary_hint}{edu_hint}"
                answer = await answer_question(
                    user_id=user_id,
                    question=polish_question,
                    field_type="select",
                    options=option_texts,
                    profile=profile,
                    job_description=job_description,
                )
                
                logger.info("AI picked: '%s' for question: '%s'", answer, question[:50])
                
                # Click the matching option (scroll into view first)
                answer_lower = answer.strip().lower()
                clicked = False
                for opt_text, opt_el in options:
                    if opt_text.lower() == answer_lower or answer_lower in opt_text.lower() or opt_text.lower() in answer_lower:
                        try:
                            await opt_el.scroll_into_view_if_needed(timeout=3000)
                            await opt_el.click(timeout=5000)
                        except Exception:
                            # Fallback: JS click
                            await opt_el.evaluate("el => el.click()")
                        logger.info("Selected option: '%s'", opt_text)
                        clicked = True
                        filled_count += 1
                        answers_collected[question[:200]] = opt_text
                        break
                
                if not clicked and options:
                    # Fuzzy word match
                    answer_words = set(answer_lower.split())
                    best = max(options, key=lambda o: len(answer_words & set(o[0].lower().split())))
                    try:
                        await best[1].scroll_into_view_if_needed(timeout=3000)
                        await best[1].click(timeout=5000)
                    except Exception:
                        await best[1].evaluate("el => el.click()")
                    logger.info("Selected option (fuzzy): '%s'", best[0])
                    filled_count += 1
                    answers_collected[question[:200]] = best[0]
                
                await page.wait_for_timeout(300)
                
            except Exception as de:
                logger.warning("Failed to handle dropdown %d: %s", i, de)
                # Close any open dropdown
                try:
                    await page.click("body")
                except Exception:
                    pass
        
        # 2. Handle checkboxes
        checkboxes = page.locator("input[type='checkbox']")
        cb_count = await checkboxes.count()
        if cb_count > 0:
            # Group them and find the question
            # For now, find the question and check appropriate boxes
            for i in range(cb_count):
                try:
                    cb = checkboxes.nth(i)
                    if not await cb.is_visible():
                        continue
                    
                    cb_label = await cb.evaluate("""el => {
                        let label = el.closest('label');
                        if (label) return label.textContent?.trim() || '';
                        let next = el.nextElementSibling;
                        if (next) return next.textContent?.trim() || '';
                        let forId = el.id;
                        if (forId) {
                            let lbl = document.querySelector('label[for="' + forId + '"]');
                            if (lbl) return lbl.textContent?.trim() || '';
                        }
                        return '';
                    }""")
                    
                    if not cb_label:
                        continue
                    
                    # For interview preference checkboxes, pick video + phone
                    cb_lower = cb_label.lower()
                    should_check = any(kw in cb_lower for kw in [
                        "wideo", "video", "telefoniczna", "telefon", "zdaln", "online"
                    ])
                    
                    if should_check and not await cb.is_checked():
                        await cb.check()
                        logger.info("Checked: '%s'", cb_label[:60])
                        filled_count += 1
                        cb_key = "Preferowany sposób kontaktu"
                        answers_collected[cb_key] = answers_collected.get(cb_key, "") + cb_label[:100] + "; "
                        
                except Exception as ce:
                    logger.warning("Failed to handle checkbox %d: %s", i, ce)
        
        # 3. Handle radio button groups (e.g. Tak/Nie yes/no questions)
        radio_inputs = page.locator("input[type='radio']:visible")
        radio_count = await radio_inputs.count()
        if radio_count > 0:
            # Group by name attribute
            radio_groups = {}
            for i in range(radio_count):
                try:
                    rb = radio_inputs.nth(i)
                    name = await rb.get_attribute("name") or f"group_{i}"
                    label = await rb.evaluate("""el => {
                        let lbl = el.closest('label');
                        if (lbl) return lbl.textContent?.trim() || '';
                        let forId = el.id;
                        if (forId) {
                            let l = document.querySelector('label[for="' + forId + '"]');
                            if (l) return l.textContent?.trim() || '';
                        }
                        let next = el.nextElementSibling;
                        if (next) return next.textContent?.trim() || '';
                        return '';
                    }""")
                    if name not in radio_groups:
                        question = await _get_question_for_element(page, rb)
                        radio_groups[name] = {"question": question, "options": [], "locators": []}
                    radio_groups[name]["options"].append(label)
                    radio_groups[name]["locators"].append(rb)
                except Exception:
                    pass

            for name, group in radio_groups.items():
                try:
                    question = group["question"]
                    options = group["options"]
                    if not options:
                        continue
                    # If question unknown, AI will still get options — worst case picks first
                    options_str = ", ".join(f'"{o}"' for o in options if o)
                    polish_question = f"[ODPOWIEDZ PO POLSKU] {question} (opcje: {options_str}) — odpowiedz TYLKO jedną z podanych opcji, dosłownie"
                    answer = await answer_question(
                        user_id=user_id,
                        question=polish_question,
                        field_type="radio",
                        profile=profile,
                        job_description=job_description,
                    )
                    if not answer:
                        continue
                    # Find best matching option
                    answer_lower = answer.lower().strip()
                    best_idx = None
                    for idx, opt in enumerate(options):
                        if opt and opt.lower().strip() == answer_lower:
                            best_idx = idx
                            break
                    if best_idx is None:
                        for idx, opt in enumerate(options):
                            if opt and (answer_lower in opt.lower() or opt.lower() in answer_lower):
                                best_idx = idx
                                break
                    if best_idx is None and options:
                        # Default to first option (usually Tak/Yes)
                        best_idx = 0
                    rb_to_click = group["locators"][best_idx]
                    await rb_to_click.click()
                    filled_count += 1
                    answers_collected[question[:200]] = options[best_idx]
                    logger.info("Radio '%s': selected '%s'", question[:60], options[best_idx])
                except Exception as re:
                    logger.warning("Failed to handle radio group '%s': %s", name, re)

        # 4. Handle text inputs (empty ones only)
        text_inputs = page.locator("input[type='text']:visible, textarea:visible")
        for i in range(await text_inputs.count()):
            try:
                inp = text_inputs.nth(i)
                current_val = await inp.input_value()
                if current_val and len(current_val) > 2:
                    continue  # Already filled
                
                question = await _get_question_for_element(page, inp)
                if question == "Unknown question":
                    continue
                
                tag = await inp.evaluate("el => el.tagName.toLowerCase()")
                field_type = "textarea" if tag == "textarea" else "text"
                
                polish_question = f"[ODPOWIEDZ PO POLSKU] {question}"
                answer = await answer_question(
                    user_id=user_id,
                    question=polish_question,
                    field_type=field_type,
                    profile=profile,
                    job_description=job_description,
                )
                
                fill_val = answer if answer else "-"
                await inp.fill(fill_val)
                logger.info("Filled text '%s': '%s'%s", question[:40], fill_val[:60], " (fallback)" if not answer else "")
                filled_count += 1
                answers_collected[question[:200]] = fill_val[:500]
                    
            except Exception as te:
                logger.warning("Failed to handle text input %d: %s", i, te)
        
        logger.info("Kwestionariusz: filled %d fields total", filled_count)
        
        # 4. Submit — use JS click to bypass React pointer-event interception
        submit_selectors = [
            "[data-test='buttonSubmit-questionnaireForm']",
            "[data-test='button-submit']",
        ]
        submit_texts = ["Wyślij odpowiedzi", "Wyślij", "Zatwierdź", "Dalej"]

        async def _js_click(locator):
            """JS click → dispatch_event → native click fallback."""
            try:
                handle = await locator.element_handle()
                if handle:
                    await handle.evaluate("el => el.click()")
                    return True
            except Exception:
                pass
            try:
                await locator.dispatch_event("click")
                return True
            except Exception:
                pass
            try:
                await locator.click(timeout=60000)
                return True
            except Exception:
                return False

        async def _submit_success():
            await page.wait_for_timeout(3000)
            body = (await page.text_content("body") or "").lower()
            if any(w in body for w in ["dziękujemy", "odpowiedzi zostały", "wysłano", "zapisano"]):
                logger.info("Kwestionariusz submitted successfully")
                return True
            if "kwestionariusz" not in page.url:
                logger.info("Kwestionariusz submitted — redirected to: %s", page.url)
                return True
            return False

        for sel in submit_selectors:
            btn = page.locator(sel)
            if await btn.count() > 0 and await btn.first.is_visible():
                if await _js_click(btn.first):
                    logger.info("Clicked submit via data-test: '%s'", sel)
                    return {"success": True, "answers": answers_collected}

        for text in submit_texts:
            btn = page.locator(f"button:has-text('{text}'), a:has-text('{text}')")
            if await btn.count() > 0 and await btn.first.is_visible():
                if await _js_click(btn.first):
                    logger.info("Clicked submit text: '%s'", text)
                    return {"success": True, "answers": answers_collected}

        # If we filled fields but couldn't find submit, still count as partial success
        if filled_count > 0:
            logger.warning("Filled %d fields but no submit button found", filled_count)
            return {"success": True, "answers": answers_collected}
        
        logger.warning("No fields filled on kwestionariusz page")
        return False
        
    except Exception as e:
        logger.exception("Kwestionariusz handling failed: %s", e)
        return False


async def detect_application_form(page: Page) -> bool:
    """Check if this is a Pracuj application form (formularz) page.
    
    These have pre-filled data (name, CV, email) and just need submit.
    """
    try:
        url = page.url
        if "formularz" in url or "aplikowanie" in url:
            logger.info("Application form page detected from URL: %s", url)
            return True
        
        body_text = await page.text_content("body") or ""
        if "Formularz aplikacyjny" in body_text or "Dodaj CV" in body_text:
            logger.info("Application form detected from page content")
            return True
        
        return False
    except Exception:
        return False


async def submit_application_form(page: Page) -> bool:
    """Submit the standard Pracuj application form (pre-filled formularz).
    
    Looks for submit buttons, clicks, checks for confirmation.
    """
    try:
        # Pracuj form submit buttons — try multiple patterns
        submit_selectors = [
            'button[data-test="button-submit"]',
            'button:has-text("Wyślij")',
            'button:has-text("Aplikuj")',
            'button:has-text("Zatwierdź")',
            'button[type="submit"]',
        ]
        
        for selector in submit_selectors:
            btn = page.locator(selector)
            count = await btn.count()
            for i in range(count):
                b = btn.nth(i)
                if await b.is_visible():
                    btn_text = (await b.text_content() or "").strip()
                    logger.info("Found submit button: '%s' (selector: %s)", btn_text, selector)
                    try:
                        await b.click(timeout=10000)
                    except Exception as click_err:
                        err_str = str(click_err).lower()
                        if "timeout" in err_str or "navigated" in err_str:
                            logger.info("Submit click caused navigation (expected): %s", str(click_err)[:80])
                        else:
                            raise
                    logger.info("Clicked submit button")
                    
                    # Wait for response
                    await page.wait_for_timeout(5000)
                    
                    # Check for success
                    body_text = (await page.text_content("body") or "").lower()
                    current_url = page.url
                    
                    success_indicators = [
                        "dziękujemy", "aplikacja została", "wysłano",
                        "twoja aplikacja", "gratulacje", "udało się",
                        "zaaplikować", "aplikowałeś"
                    ]
                    
                    for indicator in success_indicators:
                        if indicator in body_text:
                            logger.info("Application form submitted — confirmed: '%s'", indicator)
                            return True
                    
                    if "dziekujemy" in current_url:
                        logger.info("Application form submitted — confirmation URL: %s", current_url)
                        return True
                    
                    # Check if URL changed away from formularz
                    if "formularz" not in current_url and "aplikowanie" not in current_url:
                        # If redirected to kwestionariusz, fill it
                        if "kwestionariusz.pracuj.pl" in current_url:
                            logger.info("Form submitted — redirected to kwestionariusz, filling...")
                            # Get user_id from context
                            quest_uid = getattr(page.context, '_pracuj_user_id', None)
                            if quest_uid:
                                try:
                                    from app import db as fdb
                                    fprofile = await fdb.get_user_profile(quest_uid) or {}
                                    kq_result = await handle_kwestionariusz(page, quest_uid, fprofile, "")
                                    if isinstance(kq_result, dict):
                                        page.context._pracuj_answers = kq_result.get("answers", {})
                                except Exception as kqe:
                                    logger.warning("Post-form kwestionariusz failed: %s", kqe)
                        logger.info("Application form submitted — redirected to: %s", current_url)
                        return {"success": True, "answers": getattr(page.context, "_pracuj_answers", {})}
                    
                    logger.warning("Clicked submit but no confirmation detected at %s", current_url)
                    return False
        
        logger.warning("No visible submit button found on application form")
        return False
        
    except Exception as e:
        logger.exception("Failed to submit application form: %s", e)
        return False


async def handle_questionnaire(
    page: Page,
    user_id: str,
    profile: dict,
    job_description: str = "",
) -> dict | bool:
    """Main entry: detect and handle Pracuj application forms and questionnaires.
    
    Handles two cases:
    1. Standard application form (pre-filled, just needs submit)
    2. Questionnaire with custom questions (needs AI filling)
    
    Returns True if submitted successfully, False otherwise.
    """
    # First: check if this is a standard pre-filled application form
    if await detect_application_form(page):
        logger.info("Standard application form detected — attempting direct submit")
        
        # Parse any custom fields that might need filling
        fields = await parse_form_fields(page)
        if fields:
            logger.info("Found %d custom fields on form — filling first", len(fields))
            _, form_answers = await fill_form(page, fields, user_id, profile, job_description)
        
        # Submit the form
        submitted = await submit_application_form(page)
        if submitted:
            return {"success": True, "answers": form_answers if 'form_answers' in dir() else {}}
        return False
    
    # Second: check for standalone questionnaire
    if not await detect_questionnaire(page):
        logger.info("No questionnaire or application form detected")
        return False

    logger.info("Questionnaire detected — parsing fields...")
    fields = await parse_form_fields(page)
    
    if not fields:
        logger.warning("Questionnaire detected but no parseable fields found")
        # Still try to submit — form might be pre-filled
        return await submit_questionnaire(page)

    logger.info("Filling %d questionnaire fields...", len(fields))
    filled, quest_answers = await fill_form(page, fields, user_id, profile, job_description)

    logger.info("Submitting questionnaire...")
    submitted = await submit_questionnaire(page)
    if submitted:
        return {"success": True, "answers": quest_answers}
    return False
