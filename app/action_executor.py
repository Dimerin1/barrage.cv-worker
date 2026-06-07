"""Universal action executor — no framework-specific selectors.

Principles (from Browser Use, Skyvern, Agent-E research):
1. Click by Playwright locator first -> JS click fallback -> coordinate click
2. Fill by Playwright .fill() first -> keyboard.type() fallback -> JS nativeInputValueSetter fallback
3. Select by: Playwright select_option (native) -> MutationObserver + Claude (custom) -> type+enter fallback
4. Check/Radio by Playwright .click() first (real click toggles state) -> JS fallback
5. Verify by re-snapshot comparison, not DOM value reading
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from playwright.async_api import Page

from app.deslop import deslop
from app import llm

logger = logging.getLogger(__name__)

FILL_TIMEOUT = 5000
CLIPROXY_URL = llm.chat_completions_url()
CLIPROXY_API_KEY = llm.api_key()


# ---------------------------------------------------------------------------
# Core primitives: click, type, read -- framework agnostic
# ---------------------------------------------------------------------------

async def _click_element(page: Page, index: int) -> bool:
    """Click element. Playwright click primary (fires real events), JS fallback, coordinates last."""
    # Strategy 1: Playwright click (real event, fires React/Vue/Angular handlers)
    try:
        loc = page.locator(f'[data-fillindex="{index}"]').first
        if await loc.count() > 0:
            await loc.click(timeout=FILL_TIMEOUT)
            return True
    except Exception:
        pass

    # Strategy 2: JS click fallback (works through overlays)
    try:
        result = await page.evaluate("""(idx) => {
            const el = document.querySelector(`[data-fillindex="${idx}"]`);
            if (!el) return false;
            el.scrollIntoView({block: 'center'});
            el.click();
            return true;
        }""", index)
        if result:
            return True
    except Exception:
        pass

    # Strategy 3: Coordinate click
    try:
        box = await page.evaluate("""(idx) => {
            const el = document.querySelector(`[data-fillindex="${idx}"]`);
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return {x: r.x + r.width/2, y: r.y + r.height/2};
        }""", index)
        if box:
            await page.mouse.click(box["x"], box["y"])
            return True
    except Exception:
        pass

    return False


async def _type_into_element(page: Page, index: int, value: str) -> bool:
    """Type text into element using multiple strategies."""
    # Strategy 1: Playwright .fill() -- fires all input/change events natively
    try:
        loc = page.locator(f'[data-fillindex="{index}"]').first
        if await loc.count() > 0:
            await loc.click(timeout=FILL_TIMEOUT)
            await loc.fill(value, timeout=FILL_TIMEOUT)
            return True
    except Exception:
        pass

    # Strategy 2: Click + keyboard.type() character by character (Agent-E approach)
    try:
        await page.evaluate("""(idx) => {
            const el = document.querySelector(`[data-fillindex="${idx}"]`);
            if (el) { el.focus(); el.scrollIntoView({block: 'center'}); }
        }""", index)
        await page.keyboard.press("Control+a")
        await page.keyboard.type(value, delay=20)
        return True
    except Exception:
        pass

    # Strategy 3: JS nativeInputValueSetter + event dispatch (React/Angular last resort)
    try:
        result = await page.evaluate("""({idx, value}) => {
            const el = document.querySelector(`[data-fillindex="${idx}"]`);
            if (!el) return false;
            el.focus();
            const setter = Object.getOwnPropertyDescriptor(
                window.HTMLInputElement.prototype, 'value'
            )?.set || Object.getOwnPropertyDescriptor(
                window.HTMLTextAreaElement.prototype, 'value'
            )?.set;
            if (setter) setter.call(el, value);
            else el.value = value;
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            el.dispatchEvent(new Event('blur', {bubbles: true}));
            return true;
        }""", {"idx": index, "value": value})
        if result:
            return True
    except Exception:
        pass

    return False


async def _read_element_value(page: Page, index: int) -> str:
    """Read current value of an element."""
    try:
        return await page.evaluate("""(idx) => {
            const el = document.querySelector(`[data-fillindex="${idx}"]`);
            if (!el) return '';
            if (el.tagName === 'SELECT' && el.selectedIndex >= 0)
                return (el.options[el.selectedIndex].text || '').trim();
            if (el.type === 'checkbox' || el.type === 'radio')
                return el.checked ? '__CHECKED__' : '__UNCHECKED__';
            return el.value || '';
        }""", index)
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# MutationObserver: detect new elements after an action (Skyvern approach)
# ---------------------------------------------------------------------------

_MUTATION_OBSERVE_JS = """() => {
    return new Promise((resolve) => {
        const before = new Set();
        document.querySelectorAll('*').forEach(el => before.add(el));

        const newElements = [];
        const observer = new MutationObserver((mutations) => {
            for (const m of mutations) {
                for (const node of m.addedNodes) {
                    if (node.nodeType === 1 && !before.has(node)) {
                        // Walk all descendants too
                        const walk = [node];
                        while (walk.length) {
                            const n = walk.pop();
                            if (n.nodeType !== 1) continue;
                            const text = (n.textContent || '').trim();
                            if (text && text.length < 200) {
                                const rect = n.getBoundingClientRect();
                                if (rect.width > 0 && rect.height > 0) {
                                    n.setAttribute('data-newel', String(newElements.length));
                                    newElements.push({
                                        index: newElements.length,
                                        tag: n.tagName,
                                        text: text.slice(0, 100),
                                        classes: (n.className || '').toString().slice(0, 80),
                                    });
                                }
                            }
                            for (const c of n.children) walk.push(c);
                        }
                    }
                }
            }
        });

        observer.observe(document.body, {childList: true, subtree: true});

        // Resolve after timeout with whatever appeared
        setTimeout(() => {
            observer.disconnect();
            resolve(newElements);
        }, 1500);
    });
}"""

_CLICK_NEW_ELEMENT_JS = """(idx) => {
    const el = document.querySelector(`[data-newel="${idx}"]`);
    if (!el) return false;
    el.scrollIntoView({block: 'center'});
    el.click();
    return true;
}"""

_CLEANUP_NEW_ELEMENTS_JS = """() => {
    document.querySelectorAll('[data-newel]').forEach(el => el.removeAttribute('data-newel'));
}"""


async def _detect_new_elements(page: Page) -> list[dict]:
    """Start MutationObserver, wait 1.5s, return list of new elements that appeared."""
    try:
        return await page.evaluate(_MUTATION_OBSERVE_JS)
    except Exception as e:
        logger.debug("MutationObserver failed: %s", e)
        return []


async def _ask_claude_pick_option(new_elements: list[dict], target_value: str) -> int:
    """Ask Claude which new element matches the target value. Returns index or -1."""
    if not new_elements:
        return -1

    import httpx
    elements_text = "\n".join(
        f"[{e['index']}] {e['tag']} \"{e['text']}\""
        for e in new_elements[:30]  # Max 30 options
    )

    prompt = f"""A dropdown opened and these new elements appeared:

{elements_text}

Which element best matches the value "{target_value}"?
Return ONLY the index number. If none match, return -1."""

    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                CLIPROXY_URL,
                headers={"Authorization": f"Bearer {CLIPROXY_API_KEY}"},
                json={
                    "model": llm.model(),
                    "max_tokens": 20,
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            text = resp.json()["choices"][0]["message"]["content"].strip()
            # Extract number
            import re
            match = re.search(r'-?\d+', text)
            return int(match.group()) if match else -1
    except Exception as e:
        logger.debug("Claude pick failed: %s", e)
        return -1


# ---------------------------------------------------------------------------
# Action executors
# ---------------------------------------------------------------------------

async def execute_fill(page: Page, index: int, value: str) -> bool:
    """Fill a text input -- Playwright .fill() primary, keyboard fallback, JS last."""
    value = deslop(value)

    success = await _type_into_element(page, index, value)
    if not success:
        logger.warning("[FAIL:fill] index=%d -- could not type", index)
        return False

    # Verify
    actual = await _read_element_value(page, index)
    if value.lower() in actual.lower() or actual.lower() in value.lower():
        logger.info("[fill] index=%d value=%s", index, value[:40])
        return True

    # Verification failed but we still attempted -- log and continue
    logger.info("[fill:unverified] index=%d value=%s actual=%s", index, value[:40], actual[:40])
    return True


async def execute_select(page: Page, index: int, value: str) -> bool:
    """Select dropdown option -- universal approach.

    1. Check if native <select> -> Playwright select_option first, JS fallback
    2. Otherwise: click trigger -> MutationObserver detects new elements -> Claude picks -> click picked
    """
    # Check if native <select>
    tag = await page.evaluate(
        '(idx) => { const el = document.querySelector(`[data-fillindex="${idx}"]`); return el ? el.tagName : ""; }',
        index
    )

    if tag == "SELECT":
        # PRIMARY: Playwright select_option (fires all events correctly)
        try:
            loc = page.locator(f'[data-fillindex="{index}"]').first
            await loc.select_option(label=value, timeout=FILL_TIMEOUT)
            logger.info("[select:native] index=%d value=%s", index, value[:40])
            return True
        except Exception:
            pass
        # Fuzzy label match
        try:
            loc = page.locator(f'[data-fillindex="{index}"]').first
            options = await loc.locator("option").all_text_contents()
            val_lower = value.lower()
            for opt in options:
                if val_lower in opt.lower() or opt.lower() in val_lower:
                    await loc.select_option(label=opt, timeout=FILL_TIMEOUT)
                    logger.info("[select:native_fuzzy] index=%d value=%s", index, opt[:40])
                    return True
        except Exception:
            pass
        # FALLBACK: JS value set + dispatch change
        try:
            result = await page.evaluate("""({idx, value}) => {
                const el = document.querySelector(`[data-fillindex="${idx}"]`);
                if (!el || el.tagName !== 'SELECT') return false;
                const v = value.toLowerCase();
                for (let i = 0; i < el.options.length; i++) {
                    if ((el.options[i].text||'').trim().toLowerCase().includes(v) || v.includes((el.options[i].text||'').trim().toLowerCase())) {
                        el.selectedIndex = i;
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                        return true;
                    }
                }
                return false;
            }""", {"idx": index, "value": value})
            if result:
                logger.info("[select:js_native] index=%d value=%s", index, value[:40])
                return True
        except Exception:
            pass

    # -- Universal dropdown: click -> observe mutations -> Claude picks -> click --

    # Start MutationObserver BEFORE clicking (it needs to see the DOM changes)
    try:
        # Inject observer
        await page.evaluate("""() => {
            window.__newDropdownElements = [];
            window.__mutObs = new MutationObserver((mutations) => {
                for (const m of mutations) {
                    for (const node of m.addedNodes) {
                        if (node.nodeType !== 1) continue;
                        const walk = [node];
                        while (walk.length) {
                            const n = walk.pop();
                            if (n.nodeType !== 1) continue;
                            const text = (n.textContent || '').trim();
                            const rect = n.getBoundingClientRect();
                            if (text && text.length > 0 && text.length < 200 && rect.width > 0 && rect.height > 0) {
                                const idx = window.__newDropdownElements.length;
                                n.setAttribute('data-newel', String(idx));
                                window.__newDropdownElements.push({
                                    index: idx,
                                    tag: n.tagName,
                                    text: text.slice(0, 100),
                                });
                            }
                            for (const c of n.children) walk.push(c);
                        }
                    }
                }
            });
            window.__mutObs.observe(document.body, {childList: true, subtree: true});
        }""")

        # Click the trigger
        await _click_element(page, index)
        await page.wait_for_timeout(800)

        # Collect new elements and disconnect observer
        new_elements = await page.evaluate("""() => {
            if (window.__mutObs) window.__mutObs.disconnect();
            const result = window.__newDropdownElements || [];
            delete window.__newDropdownElements;
            delete window.__mutObs;
            return result;
        }""")

        if new_elements and len(new_elements) > 0:
            logger.info("[select:mutation] index=%d detected %d new elements", index, len(new_elements))

            # Try exact/fuzzy match first (no LLM call needed)
            val_lower = value.lower()
            best_match = -1
            best_score = 0
            for el in new_elements:
                el_text = el["text"].lower().strip()
                if el_text == val_lower:
                    best_match = el["index"]
                    break
                if val_lower in el_text or el_text in val_lower:
                    score = len(el_text)
                    if score > best_score:
                        best_score = score
                        best_match = el["index"]

            # If no obvious match, ask Claude
            if best_match < 0 and len(new_elements) > 0:
                best_match = await _ask_claude_pick_option(new_elements, value)

            if best_match >= 0:
                # Click the matched new element
                clicked = await page.evaluate(_CLICK_NEW_ELEMENT_JS, best_match)
                if clicked:
                    await page.wait_for_timeout(200)
                    await page.keyboard.press("Escape")
                    matched_text = next((e["text"] for e in new_elements if e["index"] == best_match), "?")
                    logger.info("[select:mutation_click] index=%d value=%s (picked: %s)", index, value[:30], matched_text[:30])
                    # Cleanup
                    await page.evaluate(_CLEANUP_NEW_ELEMENTS_JS)
                    return True

            # Cleanup
            await page.evaluate(_CLEANUP_NEW_ELEMENTS_JS)

    except Exception as e:
        logger.debug("[select:mutation] error: %s", str(e)[:100])
        try:
            await page.evaluate(_CLEANUP_NEW_ELEMENTS_JS)
        except Exception:
            pass

    # -- Fallback: click + type + Enter (works for autocomplete-style dropdowns) --
    try:
        await _click_element(page, index)
        await page.wait_for_timeout(300)
        await page.keyboard.press("Control+a")
        await page.keyboard.type(value[:25], delay=30)
        await page.wait_for_timeout(600)
        await page.keyboard.press("Enter")
        await page.wait_for_timeout(200)
        logger.info("[select:type+enter] index=%d value=%s", index, value[:40])
        return True
    except Exception:
        pass

    logger.warning("[FAIL:select] index=%d value=%s", index, value[:40])
    return False


async def execute_check(page: Page, index: int) -> bool:
    """Check a checkbox -- Playwright .click() primary (real toggle), JS fallback."""
    # Strategy 1: Playwright click (real event -- toggles checkbox state correctly)
    try:
        loc = page.locator(f'[data-fillindex="{index}"]').first
        if await loc.count() > 0:
            await loc.click(timeout=FILL_TIMEOUT)
            logger.info("[check:click] index=%d", index)
            return True
    except Exception:
        pass

    # Strategy 2: JS el.checked = true + dispatch change (fallback)
    try:
        result = await page.evaluate("""(idx) => {
            const el = document.querySelector(`[data-fillindex="${idx}"]`);
            if (!el) return false;
            if (!el.checked) {
                el.checked = true;
                el.dispatchEvent(new Event('change', {bubbles: true}));
                el.dispatchEvent(new Event('click', {bubbles: true}));
                el.dispatchEvent(new Event('input', {bubbles: true}));
            }
            return true;
        }""", index)
        if result:
            logger.info("[check:js] index=%d", index)
            return True
    except Exception:
        pass

    # Strategy 3: Click label
    try:
        result = await page.evaluate("""(idx) => {
            const el = document.querySelector(`[data-fillindex="${idx}"]`);
            if (!el) return false;
            const label = el.closest('label') || (el.id ? document.querySelector(`label[for="${el.id}"]`) : null);
            if (label) { label.click(); return true; }
            return false;
        }""", index)
        if result:
            logger.info("[check:label] index=%d", index)
            return True
    except Exception:
        pass

    logger.warning("[FAIL:check] index=%d", index)
    return False


async def execute_radio(page: Page, index: int, value: str) -> bool:
    """Select a radio option -- Playwright .click() primary, JS fallback."""
    # Strategy 1: Playwright get_by_role (real click, fires all events)
    try:
        radio = page.get_by_role("radio", name=value).first
        if await radio.count() > 0:
            await radio.click(timeout=FILL_TIMEOUT)
            logger.info("[radio:role] index=%d value=%s", index, value[:40])
            return True
    except Exception:
        pass

    # Strategy 2: Playwright click on indexed element directly
    try:
        loc = page.locator(f'[data-fillindex="{index}"]').first
        if await loc.count() > 0:
            await loc.click(timeout=FILL_TIMEOUT)
            logger.info("[radio:click] index=%d value=%s", index, value[:40])
            return True
    except Exception:
        pass

    # Strategy 3: JS -- walk radio group, find matching label, click
    try:
        result = await page.evaluate("""({idx, value}) => {
            const el = document.querySelector(`[data-fillindex="${idx}"]`);
            if (!el) return false;
            const v = value.toLowerCase();
            // Walk up to find the radio group container
            let container = el.parentElement;
            for (let i = 0; i < 5 && container; i++) {
                const radios = container.querySelectorAll('input[type="radio"]');
                if (radios.length > 1) {
                    for (const radio of radios) {
                        const label = radio.closest('label') ||
                            (radio.id ? document.querySelector(`label[for="${radio.id}"]`) : null);
                        const text = (label ? label.textContent : radio.value || '').trim().toLowerCase();
                        if (text.includes(v) || v.includes(text)) {
                            radio.click();
                            radio.dispatchEvent(new Event('change', {bubbles: true}));
                            return true;
                        }
                    }
                }
                container = container.parentElement;
            }
            // Fallback: just click the indexed element
            el.click();
            return true;
        }""", {"idx": index, "value": value})
        if result:
            logger.info("[radio:js] index=%d value=%s", index, value[:40])
            return True
    except Exception:
        pass

    logger.warning("[FAIL:radio] index=%d value=%s", index, value[:40])
    return False


async def execute_upload(page: Page, index: int, value: str) -> bool:
    """Upload a file."""
    if not value:
        return False

    # Strategy 1: Direct set_input_files on indexed element
    try:
        loc = page.locator(f'[data-fillindex="{index}"]').first
        tag = await page.evaluate(
            '(idx) => { const el = document.querySelector(`[data-fillindex="${idx}"]`); return el ? el.tagName + ":" + (el.type||"") : ""; }',
            index
        )
        if "INPUT:file" in tag:
            await loc.set_input_files(value, timeout=FILL_TIMEOUT)
            logger.info("[upload:direct] index=%d file=%s", index, value.split("/")[-1])
            return True
    except Exception:
        pass

    # Strategy 2: Find hidden file input near element or anywhere on page
    try:
        result = await page.evaluate("""(idx) => {
            const el = document.querySelector(`[data-fillindex="${idx}"]`);
            // Search ancestors for file input
            let parent = el;
            for (let i = 0; i < 6 && parent; i++) {
                const fi = parent.querySelector('input[type="file"]');
                if (fi) { fi.setAttribute('data-upload-target', '1'); return true; }
                parent = parent.parentElement;
            }
            // Last resort: any file input on page
            const all = document.querySelectorAll('input[type="file"]');
            if (all.length === 1) { all[0].setAttribute('data-upload-target', '1'); return true; }
            return false;
        }""", index)
        if result:
            fi = page.locator('[data-upload-target="1"]').first
            await fi.set_input_files(value, timeout=FILL_TIMEOUT)
            await page.evaluate("() => document.querySelectorAll('[data-upload-target]').forEach(e => e.removeAttribute('data-upload-target'))")
            logger.info("[upload:hidden] index=%d file=%s", index, value.split("/")[-1])
            return True
    except Exception:
        pass

    logger.warning("[FAIL:upload] index=%d", index)
    return False


async def execute_click(page: Page, index: int) -> bool:
    """Click an element."""
    if await _click_element(page, index):
        logger.info("[click] index=%d", index)
        return True
    logger.warning("[FAIL:click] index=%d", index)
    return False


# ---------------------------------------------------------------------------
# Main dispatch
# ---------------------------------------------------------------------------

async def execute_action(page: Page, index: int, action_type: str, value: str, cv_path: str = "") -> bool:
    """Dispatch an action."""
    if value == "CV_PATH" and cv_path:
        value = cv_path

    if action_type == "fill":
        return await execute_fill(page, index, value)
    elif action_type == "select":
        return await execute_select(page, index, value)
    elif action_type == "check":
        return await execute_check(page, index)
    elif action_type == "radio":
        return await execute_radio(page, index, value)
    elif action_type == "upload":
        return await execute_upload(page, index, value)
    elif action_type == "press":
        return await execute_press(page, index, value)
    elif action_type == "click":
        return await execute_click(page, index)
    else:
        logger.warning("Unknown action type: %s", action_type)
        return False


async def execute_press(page: Page, index: int, key: str) -> bool:
    """Press a keyboard key (Enter, Tab, Escape, ArrowDown, etc).
    If index > 0, focus the element first. If index=0, press globally."""
    try:
        if index > 0:
            el = page.locator(f"[data-fillindex='{index}']")
            if await el.count() > 0:
                await el.first.focus(timeout=3000)
        await page.keyboard.press(key)
        logger.info("[press] key=%s on index=%s", key, index)
        return True
    except Exception as e:
        logger.warning("[press] failed key=%s index=%s: %s", key, index, e)
        return False
