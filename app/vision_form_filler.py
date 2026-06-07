"""
Vision form filler -- executes Playwright actions to fill mapped field values
into form inputs detected by the vision engine.

Takes the output of field_mapper (list of FormField/value pairs) and physically
fills the form. Separate from mapping logic per D-07/D-10.

Fill order per D-11: text fields first, then selects, then checkboxes/radios.
"""

from __future__ import annotations

import logging
import os
import random
import re

from playwright.async_api import Page

from app.vision_types import FormField
from app.deslop import deslop
from app.ai_answerer import answer_question

logger = logging.getLogger(__name__)

FILL_TIMEOUT = 5000  # 5s timeout for all Playwright actions (not 30s default)

_TYPE_PRIORITY = {
    "text": 0, "email": 0, "tel": 0, "number": 0, "date": 0, "textarea": 0,
    "select": 1, "custom_dropdown": 1, "checkbox": 2, "radio": 2, "file": 3,
}

_TRUTHY_VALUES = {"yes", "tak", "true", "1", "on", "checked"}


def _is_truthy(value: str | None) -> bool:
    if not value:
        return False
    return bool(value.strip())


async def _scroll_to_coordinates(page: Page, x: int, y: int) -> None:
    """Scroll page so that (x, y) from full-page screenshot is visible in viewport."""
    viewport = page.viewport_size or {"height": 900}
    vh = viewport["height"]
    target_scroll = max(0, y - vh // 2)
    await page.evaluate(f"window.scrollTo(0, {target_scroll})")
    await page.wait_for_timeout(300)


async def _get_viewport_coords(page: Page, x: int, y: int) -> tuple[int, int]:
    """Convert full-page screenshot coords to viewport-relative coords."""
    scroll_y = await page.evaluate("window.scrollY")
    return x, y - scroll_y


async def _fill_text(page: Page, field: FormField, value: str) -> str:
    """Fill a text-like input with 5-level fallback chain."""
    label_text = field.label.strip()

    # 1. Vision selector (fast timeout)
    if field.selector:
        try:
            loc = page.locator(field.selector).first
            if await loc.count() > 0:
                await loc.fill(value, timeout=FILL_TIMEOUT)
                logger.info("Filled '%s' via selector: %s", label_text, value[:40])
                return "filled"
        except Exception:
            logger.debug("Selector failed for '%s': %s", label_text, field.selector)

    # 2. Label-based: find label text, then associated input (handles ASP.NET WebForms)
    if label_text:
        for strategy in [
            # Label with for= attribute
            f"label:has-text('{label_text}') + input, label:has-text('{label_text}') + textarea",
            # Label wrapping input
            f"label:has-text('{label_text}') input, label:has-text('{label_text}') textarea",
            # aria-label
            f"input[aria-label*='{label_text}' i], textarea[aria-label*='{label_text}' i]",
            # placeholder
            f"input[placeholder*='{label_text}' i], textarea[placeholder*='{label_text}' i]",
        ]:
            try:
                loc = page.locator(strategy).first
                if await loc.count() > 0 and await loc.is_visible(timeout=2000):
                    await loc.fill(value, timeout=FILL_TIMEOUT)
                    logger.info("Filled '%s' via label strategy: %s", label_text, value[:40])
                    return "filled"
            except Exception:
                continue

    # 3. Name attribute partial match from selector
    name_match = re.search(r"name=['\"]([^'\"]+)['\"]", field.selector or "")
    if name_match:
        name_val = name_match.group(1)
        try:
            loc = page.locator(f"input[name*='{name_val}' i], textarea[name*='{name_val}' i]").first
            if await loc.count() > 0:
                await loc.fill(value, timeout=FILL_TIMEOUT)
                logger.info("Filled '%s' via name partial match '%s': %s", label_text, name_val, value[:40])
                return "filled"
        except Exception:
            pass

    # 4. Coordinate-based: scroll to area, find nearest visible input
    if field.coordinates:
        x, y = field.coordinates
        await _scroll_to_coordinates(page, x, y)
        vx, vy = await _get_viewport_coords(page, x, y)
        try:
            # Use JS to find the nearest input/textarea to the coordinate
            nearest = await page.evaluate(f"""() => {{
                const inputs = document.querySelectorAll('input[type="text"], input[type="email"], input[type="tel"], input[type="number"], input:not([type]), textarea');
                let closest = null;
                let minDist = Infinity;
                for (const el of inputs) {{
                    const rect = el.getBoundingClientRect();
                    const cx = rect.left + rect.width/2;
                    const cy = rect.top + rect.height/2;
                    const dist = Math.sqrt((cx - {vx})**2 + (cy - {vy})**2);
                    if (dist < minDist && rect.width > 0 && rect.height > 0) {{
                        minDist = dist;
                        closest = el;
                    }}
                }}
                if (closest && minDist < 150) {{
                    closest.focus();
                    closest.value = '';
                    return true;
                }}
                return false;
            }}""")
            if nearest:
                active = page.locator(":focus").first
                await active.fill(value, timeout=FILL_TIMEOUT)
                logger.info("Filled '%s' via nearest-input JS: %s", label_text, value[:40])
                return "filled"
        except Exception:
            logger.debug("Nearest-input JS failed for '%s'", label_text)

    # 5. Raw coordinate click + type (last resort)
    if field.coordinates:
        x, y = field.coordinates
        await _scroll_to_coordinates(page, x, y)
        vx, vy = await _get_viewport_coords(page, x, y)
        try:
            await page.mouse.click(vx, vy)
            await page.wait_for_timeout(200)
            await page.keyboard.press("Control+a")
            await page.keyboard.type(value, delay=30)
            logger.info("Filled '%s' via raw coordinate click+type: %s", label_text, value[:40])
            return "filled"
        except Exception:
            logger.debug("Raw coordinate click+type failed for '%s'", label_text)

    raise RuntimeError(f"All fill strategies exhausted for '{label_text}'")


async def _fill_select(page: Page, field: FormField, value: str) -> str:
    """Select a dropdown option with fallbacks for native and custom dropdowns."""
    label_text = field.label.strip()

    # 1. Vision selector — native select_option (exact then fuzzy)
    if field.selector:
        try:
            await page.select_option(field.selector, label=value, timeout=FILL_TIMEOUT)
            logger.info("Selected '%s' in '%s' (native exact)", value, label_text)
            return "filled"
        except Exception:
            pass
        try:
            options = await page.locator(f"{field.selector} option").all_text_contents()
            value_lower = value.lower()
            for opt in options:
                if value_lower in opt.lower():
                    await page.select_option(field.selector, label=opt, timeout=FILL_TIMEOUT)
                    logger.info("Selected '%s' in '%s' (native fuzzy)", opt, label_text)
                    return "filled"
        except Exception:
            pass

    # 2. Label-based: find select near the label text
    if label_text:
        for strategy in [
            f"label:has-text('{label_text}') + select",
            f"label:has-text('{label_text}') select",
            f"label:has-text('{label_text}') ~ select",
        ]:
            try:
                loc = page.locator(strategy).first
                if await loc.count() > 0:
                    # Try exact then fuzzy
                    try:
                        await loc.select_option(label=value, timeout=FILL_TIMEOUT)
                        logger.info("Selected '%s' in '%s' (label-based exact)", value, label_text)
                        return "filled"
                    except Exception:
                        pass
                    options = await loc.locator("option").all_text_contents()
                    value_lower = value.lower()
                    for opt in options:
                        if value_lower in opt.lower():
                            await loc.select_option(label=opt, timeout=FILL_TIMEOUT)
                            logger.info("Selected '%s' in '%s' (label-based fuzzy)", opt, label_text)
                            return "filled"
            except Exception:
                continue

    # 3. Coordinate click + pick from popup (custom dropdowns)
    if field.coordinates:
        x, y = field.coordinates
        await _scroll_to_coordinates(page, x, y)
        vx, vy = await _get_viewport_coords(page, x, y)
        try:
            await page.mouse.click(vx, vy)
            await page.wait_for_timeout(800)

            # Try picking from visible options
            value_lower = value.lower()
            for option_selector in [
                "[role='option']", "[role='listbox'] li", "li.option",
                "div[class*='option']", ".dropdown-menu li", "ul[class*='list'] li",
            ]:
                try:
                    opts = page.locator(f"{option_selector}:visible")
                    count = await opts.count()
                    if count > 0:
                        for i in range(count):
                            opt_text = (await opts.nth(i).text_content() or "").strip()
                            if value_lower in opt_text.lower():
                                await opts.nth(i).click(timeout=FILL_TIMEOUT)
                                logger.info("Selected '%s' in '%s' (custom dropdown)", opt_text, label_text)
                                return "filled"
                except Exception:
                    continue

            # Last resort: if options from vision were provided, try text matching
            if field.options:
                for opt_text in field.options:
                    if value_lower in opt_text.lower():
                        try:
                            await page.locator(f"text='{opt_text}'").first.click(timeout=FILL_TIMEOUT)
                            logger.info("Selected '%s' in '%s' (text match)", opt_text, label_text)
                            return "filled"
                        except Exception:
                            continue
        except Exception:
            pass

    # 4. Last resort — select first non-empty option from native select
    if field.selector:
        try:
            options = await page.locator(f"{field.selector} option").all_text_contents()
            non_empty = [o.strip() for o in options if o.strip() and o.strip() not in ("---", "Wybierz", "Select", "-- Wybierz --")]
            if non_empty:
                await page.select_option(field.selector, label=non_empty[0], timeout=FILL_TIMEOUT)
                logger.warning("Selected first available option '%s' for '%s' (last resort)", non_empty[0], label_text)
                return "filled"
        except Exception:
            pass

    # If we still have options from DOM extraction, try clicking each one
    if field.options:
        for opt_text in field.options[:3]:  # Try first 3
            try:
                loc = page.locator(f"text='{opt_text}'").first
                if await loc.count() > 0 and await loc.is_visible():
                    await loc.click(timeout=FILL_TIMEOUT)
                    logger.warning("Clicked option text '%s' for '%s' (desperate fallback)", opt_text, label_text)
                    return "filled"
            except Exception:
                continue

    logger.error("All select strategies exhausted for '%s'", label_text)
    raise RuntimeError(f"All select strategies exhausted for '{label_text}'")


async def _check_element(page: Page, field: FormField) -> str:
    """Check a checkbox/radio with fallbacks for styled elements."""
    label_text = field.label.strip()

    # 1. Direct check() via selector
    if field.selector:
        try:
            await page.check(field.selector, timeout=FILL_TIMEOUT)
            logger.info("Checked '%s' via selector", label_text)
            return "filled"
        except Exception:
            pass

    # 2. Click the label text (handles hidden-input-inside-label pattern)
    if label_text:
        for strategy in [
            f"label:has-text('{label_text[:50]}')",
            f"span:has-text('{label_text[:50]}')",
            f"text='{label_text[:50]}'",
        ]:
            try:
                loc = page.locator(strategy).first
                if await loc.count() > 0:
                    await loc.click(timeout=FILL_TIMEOUT)
                    logger.info("Checked '%s' via label/text click", label_text)
                    return "filled"
            except Exception:
                continue

    # 3. Coordinate click
    if field.coordinates:
        x, y = field.coordinates
        await _scroll_to_coordinates(page, x, y)
        vx, vy = await _get_viewport_coords(page, x, y)
        try:
            await page.mouse.click(vx, vy)
            logger.info("Checked '%s' via coordinate click", label_text)
            return "filled"
        except Exception:
            pass

    raise RuntimeError(f"All check strategies exhausted for '{label_text}'")


def _normalize_text(text: str) -> str:
    """Normalize text for comparison — replace en-dashes, em-dashes, extra spaces."""
    return text.replace("–", "-").replace("—", "-").replace("\u00a0", " ").strip().lower()


async def _fill_radio(page: Page, field: FormField, value: str) -> str:
    """Click the radio option matching the value text."""
    label_text = field.label.strip()
    value_norm = _normalize_text(value)

    # 1. JS-based: find radio group from selector, match option labels
    selector = field.selector or ""
    try:
        clicked = await page.evaluate("""(args) => {
            const {selector, value} = args;
            const normalize = (t) => t.replace(/–/g, '-').replace(/—/g, '-').replace(/\\u00a0/g, ' ').trim().toLowerCase();
            const valNorm = normalize(value);

            // Find the first radio element
            let firstRadio = document.querySelector(selector);
            if (!firstRadio || firstRadio.type !== 'radio') return false;

            // Get all radios in the same group
            const radios = document.querySelectorAll(`input[name="${firstRadio.name}"]`);

            for (const radio of radios) {
                let labelText = '';
                // Try label[for=id]
                if (radio.id) {
                    const lbl = document.querySelector(`label[for="${radio.id}"]`);
                    if (lbl) labelText = lbl.textContent.trim();
                }
                // Try parent label
                if (!labelText) {
                    const parentLabel = radio.closest('label');
                    if (parentLabel) {
                        const clone = parentLabel.cloneNode(true);
                        clone.querySelectorAll('input').forEach(c => c.remove());
                        labelText = clone.textContent.trim();
                    }
                }

                const lblNorm = normalize(labelText);
                if (lblNorm && (lblNorm.includes(valNorm) || valNorm.includes(lblNorm))) {
                    // Click the label or radio
                    if (radio.id) {
                        const lbl = document.querySelector(`label[for="${radio.id}"]`);
                        if (lbl) { lbl.click(); return true; }
                    }
                    radio.click();
                    return true;
                }
            }
            return false;
        }""", {"selector": selector, "value": value})
        if clicked:
            logger.info("Selected radio '%s' = '%s' via JS group match", label_text, value[:60])
            return "filled"
    except Exception:
        logger.debug("JS radio matching failed for '%s'", label_text)

    # 2. Label-based — find any label containing the value text
    try:
        loc = page.locator(f"label:has-text('{value}')").first
        if await loc.count() > 0:
            await loc.click(timeout=FILL_TIMEOUT)
            logger.info("Selected radio '%s' = '%s' via label click", label_text, value[:60])
            return "filled"
    except Exception:
        pass

    # 3. Coordinate click (last resort)
    if field.coordinates:
        x, y = field.coordinates
        await _scroll_to_coordinates(page, x, y)
        vx, vy = await _get_viewport_coords(page, x, y)
        await page.mouse.click(vx, vy)
        logger.info("Selected radio '%s' via coordinate click", label_text)
        return "filled"

    raise RuntimeError(f"All radio strategies exhausted for '{label_text}'")


async def _fill_custom_dropdown(page: Page, field: FormField, value: str) -> str:
    """Fill a custom dropdown (selectize.js, react-select, Teamtailor, etc.).

    Strategy:
    1. Click the control to open the dropdown
    2. Wait for options to appear
    3. Match value against visible options (fuzzy)
    4. Click the matching option
    5. Fallback: type into the search input and pick first match
    """
    label_text = field.label.strip()
    value_lower = value.strip().lower()

    async def _try_click_wrapper():
        """Click the dropdown wrapper/control to open it."""
        # Try dropdown_wrapper selector first (set by DOM extractor)
        wrapper_sel = getattr(field, 'dropdown_wrapper', None)
        if wrapper_sel:
            try:
                loc = page.locator(wrapper_sel).first
                if await loc.count() > 0:
                    await loc.click(timeout=FILL_TIMEOUT)
                    return True
            except Exception:
                pass

        # Try selector (the input itself)
        if field.selector:
            try:
                loc = page.locator(field.selector).first
                if await loc.count() > 0:
                    await loc.click(timeout=FILL_TIMEOUT)
                    return True
            except Exception:
                pass

        # Try common wrapper patterns near the selector
        if field.selector:
            for wrapper_pattern in [
                f"{field.selector} >> xpath=ancestor::*[contains(@class,'selectize')]",
                f".selectize-input:near({field.selector})",
            ]:
                try:
                    loc = page.locator(wrapper_pattern).first
                    if await loc.count() > 0:
                        await loc.click(timeout=FILL_TIMEOUT)
                        return True
                except Exception:
                    continue

        # Coordinate-based click
        if field.coordinates:
            x, y = field.coordinates
            await _scroll_to_coordinates(page, x, y)
            vx, vy = await _get_viewport_coords(page, x, y)
            await page.mouse.click(vx, vy)
            return True

        return False

    async def _find_and_click_option(value_to_match: str) -> bool:
        """Search visible dropdown options and click the best match."""
        val_lower = value_to_match.strip().lower()
        option_selectors = [
            ".selectize-dropdown-content .option",
            ".selectize-dropdown-content [data-value]",
            "[class*='-option']",
            "[role='option']",
            "[role='listbox'] li",
            "li.option",
            "div[class*='option']:visible",
            ".dropdown-menu li",
            "ul[class*='list'] li",
        ]

        for opt_sel in option_selectors:
            try:
                opts = page.locator(f"{opt_sel}:visible")
                count = await opts.count()
                if count == 0:
                    # Try without :visible for selectize (may be in a separate layer)
                    opts = page.locator(opt_sel)
                    count = await opts.count()
                if count > 0:
                    # First pass: exact match
                    for i in range(count):
                        opt_text = (await opts.nth(i).text_content() or "").strip()
                        if opt_text.lower() == val_lower:
                            await opts.nth(i).click(timeout=FILL_TIMEOUT)
                            logger.info("Custom dropdown '%s': exact match '%s'", label_text, opt_text)
                            return True
                    # Second pass: contains match
                    for i in range(count):
                        opt_text = (await opts.nth(i).text_content() or "").strip()
                        if val_lower in opt_text.lower() or opt_text.lower() in val_lower:
                            await opts.nth(i).click(timeout=FILL_TIMEOUT)
                            logger.info("Custom dropdown '%s': fuzzy match '%s'", label_text, opt_text)
                            return True
            except Exception:
                continue
        return False

    # Step 1: Click to open dropdown
    opened = await _try_click_wrapper()
    if not opened:
        raise RuntimeError(f"Could not open custom dropdown for '{label_text}'")

    await page.wait_for_timeout(800)

    # Step 1.5: Read visible options — scoped to the specific dropdown control if possible
    live_options = []
    # Only read options for actual custom_dropdown fields
    if field.field_type == "custom_dropdown":
        # Try scoped selectors first (options within THIS dropdown's control)
        _scope_sel = None
        if field.selector:
            try:
                _scope_sel = await page.evaluate(
                    "(sel) => {"
                    "  const el = document.querySelector(sel);"
                    "  if (!el) return null;"
                    "  const ctrl = el.closest('.selectize-control');"
                    "  if (ctrl) { ctrl.setAttribute('data-pw-dd', '1'); return '[data-pw-dd] '; }"
                    "  return null;"
                    "}",
                    field.selector
                )
            except Exception:
                pass
        
        selectors_to_try = []
        if _scope_sel:
            selectors_to_try.extend([
                f"{_scope_sel}.selectize-dropdown-content .option",
                f"{_scope_sel}[role='option']",
            ])
        selectors_to_try.extend([
            ".selectize-dropdown-content .option",
            "[class*='-option']",
            "[role='option']",
            "[role='listbox'] li",
        ])
        
        for opt_sel in selectors_to_try:
            try:
                opts = page.locator(opt_sel)
                count = await opts.count()
                if count > 0:
                    for i in range(min(count, 50)):
                        txt = (await opts.nth(i).text_content() or "").strip()
                        if txt:
                            live_options.append(txt)
                    if live_options:
                        break
            except Exception:
                continue
        
        # Clean up marker
        if _scope_sel:
            try:
                await page.evaluate("() => { const el = document.querySelector('[data-pw-dd]'); if (el) el.removeAttribute('data-pw-dd'); }")
            except Exception:
                pass

    if live_options:
        logger.info("Custom dropdown '%s': found %d live options: %s", 
                    label_text, len(live_options), str(live_options[:5])[:200])
        
        # If the value matches an option, click it directly
        if await _find_and_click_option(value):
            return "filled"
        
        # Value doesn't match options — ask AI to pick the best option
        try:
            from app.ai_answerer import answer_question
            pick_prompt = (
                f"Pick the single best option for '{label_text}' from this list. "
                f"The candidate's profile value is: '{value}'. "
                f"Reply with ONLY the exact option text, nothing else."
            )
            ai_pick = await answer_question(
                user_id="system",
                question=pick_prompt,
                field_type="select",
                options=live_options,
                profile={},
                job_description="",
            )
            ai_pick = (ai_pick or "").strip()
            logger.info("Custom dropdown '%s': AI picked '%s'", label_text, ai_pick)
            
            if ai_pick:
                # Try exact match first
                if await _find_and_click_option(ai_pick):
                    return "filled"
                
                # Try typing the AI pick to filter
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(200)
                await _try_click_wrapper()
                await page.wait_for_timeout(500)
                await page.keyboard.type(ai_pick[:20], delay=50)
                await page.wait_for_timeout(800)
                if await _find_and_click_option(ai_pick):
                    return "filled"
        except Exception as e:
            logger.debug("AI option pick failed for '%s': %s", label_text, e)
        
        # Fallback: click first option
        try:
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(200)
            await _try_click_wrapper()
            await page.wait_for_timeout(500)
            for opt_sel in [".selectize-dropdown-content .option", "[role='option']", "[class*='-option']"]:
                opts = page.locator(opt_sel)
                if await opts.count() > 0:
                    first_text = (await opts.first.text_content() or "").strip()
                    if first_text:
                        await opts.first.click(timeout=FILL_TIMEOUT)
                        logger.info("Custom dropdown '%s': fallback to first option '%s'", label_text, first_text)
                        return "filled"
        except Exception:
            pass
    else:
        # No live options visible — try typing to trigger search
        logger.info("Custom dropdown '%s': no live options, typing to search", label_text)

    # Step 3: Type the value to filter options (selectize/react-select support search)
    try:
        await page.keyboard.type(value[:30], delay=50)
        await page.wait_for_timeout(800)

        # Try matching again after search filter
        if await _find_and_click_option(value):
            return "filled"

        # If typing produced options, click the first one as fallback
        for opt_sel in [
            ".selectize-dropdown-content .option.active",
            ".selectize-dropdown-content .option:first-child",
            "[class*='-option']",
            "[role='option']",
        ]:
            try:
                opts = page.locator(f"{opt_sel}")
                if await opts.count() > 0:
                    first_text = (await opts.first.text_content() or "").strip()
                    if first_text:
                        await opts.first.click(timeout=FILL_TIMEOUT)
                        logger.info("Custom dropdown '%s': picked first filtered option '%s'", label_text, first_text)
                        return "filled"
            except Exception:
                continue
    except Exception:
        logger.debug("Typing into custom dropdown failed for '%s'", label_text)

    # Step 4: If we have pre-extracted options, try clicking by text
    if field.options:
        # Find best match from pre-extracted options
        best_opt = None
        for opt in field.options:
            if value_lower in opt.lower() or opt.lower() in value_lower:
                best_opt = opt
                break
        if not best_opt and field.options:
            best_opt = field.options[0]  # fallback to first option

        if best_opt:
            # Clear search text first
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(300)
            opened = await _try_click_wrapper()
            await page.wait_for_timeout(500)

            try:
                loc = page.locator(f"text=\"{best_opt}\"").first
                if await loc.count() > 0:
                    await loc.click(timeout=FILL_TIMEOUT)
                    logger.info("Custom dropdown '%s': text-matched option '%s'", label_text, best_opt)
                    return "filled"
            except Exception:
                pass

    # Step 5: Press Enter (some dropdowns select highlighted option on Enter)
    try:
        await page.keyboard.press("Enter")
        logger.warning("Custom dropdown '%s': pressed Enter as last resort", label_text)
        return "filled"
    except Exception:
        pass

    raise RuntimeError(f"All custom dropdown strategies exhausted for '{label_text}'")


async def fill_form_fields(
    page: Page,
    field_mappings: list[tuple[FormField, str | None]],
    user_id=None,
    user_profile: dict | None = None,
    job_description: str = "",
    cv_path: str | None = None,
) -> dict:
    """Fill form fields using Playwright actions with multi-level fallbacks."""
    sorted_mappings = sorted(
        field_mappings,
        key=lambda pair: _TYPE_PRIORITY.get(pair[0].field_type, 99),
    )

    filled = 0
    auto_checked = 0
    skipped = 0
    unmapped = 0
    failed = 0
    ai_answered = 0
    details: list[dict] = []

    for field, value in sorted_mappings:
        status = "unknown"
        try:
            # 1. Auto-check handling (RODO/GDPR consent)
            if field.auto_check:
                status = await _check_element(page, field)
                auto_checked += 1
                logger.info("Auto-checked RODO/consent: %s", field.label[:60])
                details.append({"label": field.label, "status": status, "field_type": field.field_type, "value": str(value)[:200] if value else None})
                await page.wait_for_timeout(random.randint(200, 500))
                continue

            # 2. File upload
            if field.field_type == "file":
                if cv_path and os.path.isfile(cv_path):
                    try:
                        # Use set_input_files — works on all inputs (visible or hidden)
                        await page.set_input_files(field.selector, cv_path, timeout=FILL_TIMEOUT)
                        logger.info("set_input_files succeeded for %s", field.label)
                        
                        # For drag-drop plugins (codedropz, Dropzone): trigger their upload handler
                        # These plugins listen for input change → read files → AJAX upload
                        upload_triggered = await page.evaluate("""(sel) => {
                            const el = document.querySelector(sel);
                            if (!el || !el.files || el.files.length === 0) return 'no_files';
                            
                            // Dispatch change event (triggers codedropz/Dropzone handlers)
                            el.dispatchEvent(new Event('change', {bubbles: true}));
                            
                            // For codedropz specifically: check if the wrapper recognized the file
                            const wrapper = el.closest('.codedropz-upload-wrapper');
                            if (wrapper) return 'codedropz_change_dispatched';
                            
                            return 'standard_change_dispatched';
                        }""", field.selector)
                        logger.info("Upload event dispatch: %s", upload_triggered)
                        
                        # Wait for any AJAX upload to complete
                        await page.wait_for_timeout(5000)
                        
                        # For codedropz: AJAX upload succeeds server-side but the UI sometimes
                        # shows a false "not uploaded" error. Remove the error message so CF7
                        # client-side validation doesn't block submit.
                        await page.evaluate("""(sel) => {
                            const el = document.querySelector(sel);
                            const wrapper = el ? el.closest('.codedropz-upload-wrapper') : null;
                            if (!wrapper) return;
                            // Remove false error messages
                            const errSpan = wrapper.querySelector('.has-error-msg');
                            if (errSpan) errSpan.remove();
                            // Remove aria-invalid
                            el.setAttribute('aria-invalid', 'false');
                            // Mark wrapper as having uploads
                            wrapper.classList.add('dnd-upload-done');
                        }""", field.selector)
                        logger.info("Cleaned up codedropz error state for %s", field.label)
                        
                        status = "filled"
                        filled += 1
                    except Exception:
                        logger.exception("File upload failed for %s", field.label)
                        status = "failed"
                        failed += 1
                else:
                    status = "skipped"
                    skipped += 1
                details.append({"label": field.label, "status": status, "field_type": field.field_type, "value": str(value)[:200] if value else None})
                continue

            # 3. No mapped value — try AI answering for required fields (all types)
            if value is None:
                if field.required and user_id is not None:
                    try:
                        ai_answer = await answer_question(
                            user_id=user_id,
                            question=field.label,
                            field_type=field.field_type,
                            options=field.options or [],
                            profile=user_profile or {},
                            job_description=job_description,
                        )
                        ai_answer = deslop(ai_answer)
                        value = ai_answer
                        ai_answered += 1
                        logger.info("AI-generated answer for '%s': %s", field.label, ai_answer[:80])
                    except Exception:
                        logger.exception("AI answering failed for field: %s", field.label)

            if value is None:
                status = "unmapped"
                unmapped += 1
                details.append({"label": field.label, "status": status, "field_type": field.field_type, "value": str(value)[:200] if value else None})
                continue

            # 4. For radio/select with options: if mapped value doesn't match any option, use AI
            if field.field_type in ("radio", "select", "custom_dropdown") and field.options and value:
                value_lower = value.strip().lower()
                has_match = any(
                    value_lower in opt.lower() or opt.lower() in value_lower
                    for opt in field.options
                )
                if not has_match and user_id is not None:
                    try:
                        ai_value = await answer_question(
                            user_id=user_id,
                            question=field.label,
                            field_type=field.field_type,
                            options=field.options,
                            profile=user_profile or {},
                            job_description=job_description,
                        )
                        ai_value = deslop(ai_value)
                        value = ai_value
                        ai_answered += 1
                        logger.info("AI picked option for '%s': %s (original value '%s' didn't match options)", field.label[:60], ai_value[:80], value_lower[:40])
                    except Exception:
                        logger.warning("AI option pick failed for '%s', using original value", field.label[:60])

            # 5. Fill based on field type
            if field.field_type in ("text", "email", "tel", "number", "date", "textarea"):
                status = await _fill_text(page, field, deslop(value))
            elif field.field_type == "select":
                status = await _fill_select(page, field, value)
            elif field.field_type == "custom_dropdown":
                status = await _fill_custom_dropdown(page, field, value)
            elif field.field_type == "checkbox":
                status = await _check_element(page, field)
            elif field.field_type == "radio":
                status = await _fill_radio(page, field, value)
            else:
                status = "skipped"
                skipped += 1
                details.append({"label": field.label, "status": status, "field_type": field.field_type, "value": str(value)[:200] if value else None})
                continue

            if status == "filled":
                filled += 1
            elif status == "skipped":
                skipped += 1

        except Exception:
            status = "failed"
            failed += 1
            logger.exception("Failed to fill field: %s (type=%s)", field.label, field.field_type)

        details.append({"label": field.label, "status": status, "field_type": field.field_type, "value": str(value)[:200] if value else None})
        await page.wait_for_timeout(random.randint(200, 500))

    total = len(field_mappings)
    summary = {
        "filled": filled,
        "auto_checked": auto_checked,
        "skipped": skipped,
        "unmapped": unmapped,
        "failed": failed,
        "ai_answered": ai_answered,
        "total": total,
        "details": details,
    }

    logger.info(
        "Form fill complete: %d filled, %d auto-checked, %d AI-answered, %d skipped, %d unmapped, %d failed (of %d)",
        filled, auto_checked, ai_answered, skipped, unmapped, failed, total,
    )

    return summary
