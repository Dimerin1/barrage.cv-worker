"""
ARIA-based Claude form agent — replaces dom_extractor + field_mapper + vision_form_filler.

Zero heuristics. Takes an accessibility snapshot of the page, sends it to Claude
with the user profile, and Claude returns structured actions to execute.

Integration: called from multi_step_handler.py as a single function replacing
the extract → map → fill pipeline.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Optional

import httpx
from playwright.async_api import Page

from app.deslop import deslop
from app import llm

logger = logging.getLogger(__name__)

CLIPROXY_URL = llm.chat_completions_url()
CLIPROXY_API_KEY = llm.api_key()
MODEL = llm.model()
TIMEOUT = 60
FILL_TIMEOUT = 5000  # Playwright action timeout (ms)


# ---------------------------------------------------------------------------
# ARIA snapshot
# ---------------------------------------------------------------------------

_SNAPSHOT_JS = r"""
() => {
    // Browser Use-inspired comprehensive element detection
    // Scans ALL elements, detects interactivity via multiple signals
    
    const INTERACTIVE_TAGS = new Set(['INPUT', 'SELECT', 'TEXTAREA', 'BUTTON', 'A']);
    const INTERACTIVE_ROLES = new Set([
        'button', 'link', 'textbox', 'searchbox', 'combobox', 'listbox',
        'checkbox', 'radio', 'radiogroup', 'switch', 'slider', 'spinbutton',
        'menuitem', 'menuitemcheckbox', 'menuitemradio', 'option', 'tab',
    ]);
    const INTERACTIVE_TYPES = new Set(['text', 'email', 'tel', 'url', 'search', 'password', 'number', 'date', 'file', 'checkbox', 'radio', 'submit', 'button']);
    
    function getRole(el) {
        const ariaRole = el.getAttribute('role');
        if (ariaRole && INTERACTIVE_ROLES.has(ariaRole)) return ariaRole;
        const tag = el.tagName;
        if (tag === 'INPUT') {
            const t = (el.type || 'text').toLowerCase();
            if (t === 'checkbox') return 'checkbox';
            if (t === 'radio') return 'radio';
            if (t === 'file') return 'file';
            if (t === 'submit' || t === 'button') return 'button';
            if (t === 'hidden') return null;
            return 'textbox';
        }
        if (tag === 'SELECT') return 'combobox';
        if (tag === 'TEXTAREA') return 'textbox';
        if (tag === 'BUTTON') return 'button';
        if (tag === 'A' && el.href) return 'link';
        // Detect clickable divs/spans (Browser Use approach: check cursor + onclick)
        if (el.hasAttribute('onclick') || el.hasAttribute('tabindex')) {
            const style = getComputedStyle(el);
            if (style.cursor === 'pointer') return 'button';
        }
        if (ariaRole === 'button' || ariaRole === 'link') return ariaRole;
        return null;
    }
    
    function getAccessibleName(el) {
        // aria-label takes priority
        const ariaLabel = el.getAttribute('aria-label');
        if (ariaLabel) return ariaLabel.trim();
        // aria-labelledby
        const labelledBy = el.getAttribute('aria-labelledby');
        if (labelledBy) {
            const label = document.getElementById(labelledBy);
            if (label) return label.textContent.trim();
        }
        // label[for=id]
        if (el.id) {
            const label = document.querySelector(`label[for="${el.id}"]`);
            if (label) {
                const clone = label.cloneNode(true);
                clone.querySelectorAll('input, select, textarea').forEach(c => c.remove());
                const text = clone.textContent.trim();
                if (text) return text;
            }
        }
        // Wrapping label
        const parentLabel = el.closest('label');
        if (parentLabel) {
            const clone = parentLabel.cloneNode(true);
            clone.querySelectorAll('input, select, textarea').forEach(c => c.remove());
            const text = clone.textContent.trim();
            if (text) return text;
        }
        // placeholder
        if (el.placeholder) return el.placeholder.trim();
        // title
        if (el.title) return el.title.trim();
        // Button/link text content
        if (el.tagName === 'BUTTON' || el.tagName === 'A' || el.getAttribute('role') === 'button') {
            const text = el.textContent.trim();
            if (text && text.length < 100) return text;
        }
        // Nearby text (look at previous sibling or parent text)
        const prev = el.previousElementSibling;
        if (prev && prev.tagName !== 'INPUT' && prev.tagName !== 'SELECT') {
            const text = prev.textContent.trim();
            if (text && text.length < 80 && text.length > 1) return text;
        }
        // Parent div text for divs wrapping an input
        if (el.parentElement) {
            const siblings = el.parentElement.childNodes;
            for (const s of siblings) {
                if (s !== el && s.nodeType === 3) { // text node
                    const text = s.textContent.trim();
                    if (text && text.length < 80) return text;
                }
            }
        }
        return el.name || '';
    }
    
    function getOptions(el) {
        if (el.tagName === 'SELECT') {
            return Array.from(el.options)
                .map(o => ({value: o.value, text: o.text.trim()}))
                .filter(o => o.text && o.text !== '---' && o.text !== 'Wybierz' && o.text !== 'Select');
        }
        if (el.type === 'radio' && el.name) {
            return Array.from(document.querySelectorAll(`input[name="${el.name}"]`)).map(r => {
                let text = '';
                if (r.id) {
                    const lbl = document.querySelector(`label[for="${r.id}"]`);
                    if (lbl) { const c = lbl.cloneNode(true); c.querySelectorAll('input').forEach(x=>x.remove()); text = c.textContent.trim(); }
                }
                if (!text) {
                    const pl = r.closest('label');
                    if (pl) { const c = pl.cloneNode(true); c.querySelectorAll('input').forEach(x=>x.remove()); text = c.textContent.trim(); }
                }
                return {value: r.value, text: text || r.value};
            });
        }
        return [];
    }
    
    function isInteractive(el) {
        if (INTERACTIVE_TAGS.has(el.tagName)) return true;
        const role = el.getAttribute('role');
        if (role && INTERACTIVE_ROLES.has(role)) return true;
        if (el.hasAttribute('onclick')) return true;
        if (el.hasAttribute('contenteditable') && el.getAttribute('contenteditable') !== 'false') return true;
        if (el.tabIndex >= 0 && getComputedStyle(el).cursor === 'pointer') return true;
        return false;
    }
    
    // Scan ALL elements on the page
    const allElements = document.querySelectorAll('*');
    const nodes = [];
    const seenRadioGroups = new Set();
    let nodeIndex = 0;
    
    for (const el of allElements) {
        if (!isInteractive(el)) continue;
        
        const role = getRole(el);
        if (!role) continue;
        
        // Skip disabled
        if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
        
        // Skip hidden inputs (but NOT file/checkbox/radio — they're always styled hidden)
        if (el.tagName === 'INPUT' && el.type === 'hidden') continue;
        
        // Visibility check — lenient. Skip only truly invisible (display:none, no dimensions except for checkboxes/radios/files)
        if (el.tagName !== 'INPUT' || !['file', 'checkbox', 'radio'].includes(el.type)) {
            const rect = el.getBoundingClientRect();
            const style = getComputedStyle(el);
            if (style.display === 'none') continue;
            if (rect.width === 0 && rect.height === 0 && style.overflow === 'hidden') continue;
            // Don't filter by visibility:hidden or opacity:0 — many styled elements use these
        }
        
        // Filter <a> links — only include action-like ones
        if (el.tagName === 'A' && role === 'link') {
            const text = (el.textContent || '').trim().toLowerCase();
            const isAction = /apply|submit|send|aplikuj|wyślij|zapisz|zatwierdź|złóż|dalej|next|continue|confirm|potwierdź|save|checkout/i.test(text);
            const isButton = (el.className || '').match(/btn|button|cta|submit|apply/i) || el.getAttribute('role') === 'button';
            if (!isAction && !isButton && text.length > 30) continue; // skip long nav links
        }
        
        // Deduplicate radio groups
        if (role === 'radio' && el.name) {
            if (seenRadioGroups.has(el.name)) continue;
            seenRadioGroups.add(el.name);
        }
        
        // Inject index for executor
        el.setAttribute('data-fillindex', String(nodeIndex));
        
        const name = getAccessibleName(el);
        const options = getOptions(el);
        const required = el.required || el.getAttribute('aria-required') === 'true' || (name && name.includes('*'));
        const currentValue = (el.tagName === 'SELECT' && el.selectedIndex >= 0) ? (el.options[el.selectedIndex].text || '').trim() : (el.value || '');
        const checked = el.checked || false;
        const inputType = el.type || '';
        
        const node = {index: nodeIndex, role, name};
        nodeIndex++;
        
        if (required) node.required = true;
        if (options.length) node.options = options;
        if (currentValue && role !== 'button' && role !== 'link') node.currentValue = currentValue;
        if (checked) node.checked = true;
        if (inputType && el.tagName === 'INPUT') node.inputType = inputType;
        
        // Detect consent/RODO checkboxes
        if (role === 'checkbox') {
            const text = (name + ' ' + (el.closest('label, fieldset, div')?.textContent || '')).toLowerCase();
            const consent = ['zgod', 'przetwarzanie', 'rodo', 'dane osobowe', 'consent', 'privacy', 'regulamin', 'akceptuj', 'accept', 'data processing', 'klauzula', 'ochrona danych', 'zaznacz wszystkie'].some(p => text.includes(p));
            if (consent) node.isConsent = true;
        }
        
        nodes.push(node);
    }
    
    // Capture headings for page context
    const headings = [];
    document.querySelectorAll('h1, h2, h3').forEach(h => {
        const text = h.textContent.trim();
        if (text && text.length < 100) headings.push(text);
    });
    
    // Capture visible messages (errors, confirmations)
    const visibleMessages = [];
    const msgSelectors = [
        '.error', '.alert', '.success', '.warning', '.message',
        '[class*="error"]', '[class*="alert"]', '[class*="success"]',
        '[class*="validation"]', '[role="alert"]', '[role="status"]',
    ];
    for (const sel of msgSelectors) {
        try {
            document.querySelectorAll(sel).forEach(el => {
                const text = el.textContent.trim();
                if (text && text.length < 200 && text.length > 3) {
                    const rect = el.getBoundingClientRect();
                    if (rect.width > 0 && rect.height > 0) {
                        visibleMessages.push(text.slice(0, 150));
                    }
                }
            });
        } catch(e) {}
    }
    
    return {
        url: location.href,
        title: document.title,
        fields: nodes,
        fieldCount: nodes.length,
        headings: headings.slice(0, 5),
        visibleMessages: [...new Set(visibleMessages)].slice(0, 10),
    };
}
"""


async def get_aria_snapshot(page: Page) -> dict:
    """Extract an ARIA-like accessibility snapshot of all form fields on the page."""
    try:
        # Scroll full page to force lazy-loaded/sticky elements to render
        await page.evaluate("() => { window.scrollTo(0, document.body.scrollHeight); }")
        await page.wait_for_timeout(300)
        await page.evaluate("() => { window.scrollTo(0, 0); }")
        await page.wait_for_timeout(300)
        snapshot = await page.evaluate(_SNAPSHOT_JS)
        logger.info(
            "ARIA snapshot: %d fields on %s",
            snapshot.get("fieldCount", 0),
            snapshot.get("url", "?"),
        )
        return snapshot
    except Exception as e:
        logger.error("ARIA snapshot failed: %s", e)
        return {"fields": [], "fieldCount": 0, "url": "", "title": "", "headings": []}


# ---------------------------------------------------------------------------
# Claude call
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """\
You are a job application form-filling agent. You receive an ARIA accessibility \
tree of a web form plus a candidate's profile. Your job is to return JSON actions \
that fill the form correctly.

RULES:
1. Map each form field to the best matching profile value. Use semantic understanding, not keyword matching.
2. For select/radio fields, pick the EXACT option text from the options list. Fuzzy-match if needed (e.g., profile says "Wrocław" and option is "Wroclaw").
3. For consent/RODO checkboxes (isConsent=true), always check them.
4. For file upload fields, return action "upload" with the file path.
5. For fields you can't map to the profile, use the job description context to generate an appropriate answer.
6. SALARY: Profile salary is YEARLY. If question asks monthly, divide by 12. If hourly, divide by 2080.
7. For cover letter / message textareas: write a tailored 3-5 sentence message referencing the job title and company. Professional, concise, first person.
8. NEVER fabricate information not derivable from the profile.
9. For experience/years questions about specific tech not in skills_inventory, answer "0".
10. If there ARE form fields (textbox, checkbox, radio, select, file): skip buttons — don't return actions for them.
11. If there are NO form fields and only buttons/links: return a single {"selector": "...", "action": "click", "value": "reason"} for the most relevant Apply/Submit button or link that leads to the application form. This helps navigate from job listing pages to actual application forms. If a link points to an external application site (e.g. app.gospott.com), return a click action for that link.
12. Skip fields that already have a correct value filled in (currentValue matches what you'd fill).
13. For radio groups, return the option text to select.
14. LANGUAGE PROFICIENCY: ALWAYS check spoken_languages in the profile FIRST. The candidate's English is C2 (native-level). For ANY language-level question, pick the HIGHEST proficiency option available. Mapping: C2/Native → pick the top option (e.g. "biegły", "C2", "Native", "ojczysty", "bardzo dobra", "zaawansowana" — whichever is highest). C1 → "zaawansowany"/"C1". B2 → "średnio zaawansowany"/"B2". If options use scales like "Podstawowa/Średnia/Zaawansowana/Biegła" and profile says C2, ALWAYS pick "Biegła" (not "Zaawansowana").
15. SALARY: Check the profile for desired_salary/salary_min. Pick the option range that CONTAINS the candidate's expected salary. If no salary in profile, pick a mid-high range. NEVER pick the highest or lowest option blindly.

Return a JSON object:
{
  "actions": [
    {"selector": "CSS selector", "action": "fill", "value": "text to type"},
    {"selector": "CSS selector", "action": "select", "value": "exact option text"},
    {"selector": "CSS selector", "action": "check"},
    {"selector": "CSS selector", "action": "upload", "value": "file path"},
    {"selector": "CSS selector", "action": "radio", "value": "option text to select"}
  ],
  "confidence": 0.0-1.0,
  "notes": "any issues or ambiguities"
}

Return ONLY valid JSON, no explanation."""


def _build_user_prompt(
    snapshot: dict,
    user_profile: dict,
    job_description: str | None = None,
    cv_path: str | None = None,
) -> str:
    """Build the user message with ARIA tree + profile."""
    parts = []

    # Form context
    parts.append(f"## Page\nURL: {snapshot.get('url', '?')}")
    parts.append(f"Title: {snapshot.get('title', '?')}")
    if snapshot.get("headings"):
        parts.append(f"Headings: {', '.join(snapshot['headings'][:5])}")

    # ARIA fields
    parts.append(f"\n## Form fields ({snapshot.get('fieldCount', 0)} fields)")
    for i, field in enumerate(snapshot.get("fields", []), 1):
        line = f"{i}. [{field.get('role', '?')}] name={json.dumps(field.get('name', ''), ensure_ascii=False)}"
        line += f" selector={json.dumps(field.get('selector', ''))}"
        if field.get("required"):
            line += " REQUIRED"
        if field.get("inputType"):
            line += f" type={field['inputType']}"
        if field.get("options"):
            opts = [o["text"] for o in field["options"][:20]]
            line += f" options={json.dumps(opts, ensure_ascii=False)}"
        if field.get("currentValue"):
            line += f" current={json.dumps(field['currentValue'][:50])}"
        if field.get("checked"):
            line += " CHECKED"
        if field.get("isConsent"):
            line += " CONSENT"
        parts.append(line)

    # Profile
    parts.append("\n## Candidate profile")
    # Filter out sensitive/irrelevant keys
    skip_keys = {"password", "hashed_password", "encryption_key", "api_key"}
    for key, val in user_profile.items():
        if key.lower() in skip_keys or val is None or str(val).strip() == "":
            continue
        parts.append(f"- {key}: {val}")

    # Pre-compute salary breakdowns so the LLM doesn't have to do math
    # Priority: job listing salary > profile salary
    import re as _re
    listing_lo, listing_hi = None, None
    if job_description:
        salary_match = _re.search(
            r'(\d[\d\s]*\d)\s*(?:[-–—]|do)\s*(\d[\d\s]*\d)\s*(?:zł|PLN|netto|brutto|net)',
            job_description, _re.IGNORECASE
        )
        if salary_match:
            try:
                listing_lo = int(salary_match.group(1).replace(" ", ""))
                listing_hi = int(salary_match.group(2).replace(" ", ""))
            except ValueError:
                pass

    yearly = None
    for k in ("desired_salary", "salary_min", "salary_yearly"):
        v = user_profile.get(k)
        if v:
            try:
                yearly = int(v)
                break
            except (ValueError, TypeError):
                pass

    currency = user_profile.get("salary_currency", "PLN")
    parts.append(f"\n## PRE-COMPUTED SALARY (use these exact values for salary questions)")

    if listing_lo and listing_hi:
        listing_mid = (listing_lo + listing_hi) // 2
        listing_hourly = round(listing_mid / 168)  # ~monthly hours
        parts.append(f"- JOB LISTING salary: {listing_lo:,} - {listing_hi:,} {currency}")
        parts.append(f"- USE THIS for salary questions: midpoint = {listing_mid:,} {currency}")
        parts.append(f"- For UoP monthly ranges, pick the bracket containing {listing_mid:,}")
        parts.append(f"- For B2B hourly: estimate ~{listing_hourly} {currency}/h")
        parts.append(f"- IMPORTANT: Match the job's offered salary, NOT the candidate's desired salary")
    elif yearly and yearly > 0:
        monthly = round(yearly / 12)
        hourly = round(yearly / 2080)
        parts.append(f"- No salary in job listing — using candidate profile")
        parts.append(f"- Yearly: {yearly:,} {currency}")
        parts.append(f"- Monthly (UoP brutto): {monthly:,} {currency}")
        parts.append(f"- Hourly (B2B netto): {hourly} {currency}/h")
        parts.append(f"- For UoP monthly ranges, pick the bracket containing {monthly:,}")
        parts.append(f"- For B2B hourly ranges, pick the bracket containing {hourly}")
    else:
        parts.append(f"- No salary data available — pick a mid-high range")

    # Pre-compute language proficiency so the LLM doesn't guess
    spoken = user_profile.get("spoken_languages")
    if spoken and isinstance(spoken, (list, str)):
        import json as _json
        if isinstance(spoken, str):
            try:
                spoken = _json.loads(spoken)
            except Exception:
                spoken = []
        if isinstance(spoken, list) and len(spoken) > 0:
            parts.append(f"\n## LANGUAGE PROFICIENCY (use these exact levels)")
            for entry in spoken:
                if isinstance(entry, dict):
                    lang = entry.get("language", "")
                    prof = entry.get("proficiency", "")
                    if lang and prof:
                        hint = ""
                        pl = prof.upper()
                        if pl in ("C2", "NATIVE", "FLUENT"):
                            hint = " → pick HIGHEST option (Biegła/Fluent/C2/ojczysty)"
                        elif pl == "C1":
                            hint = " → pick zaawansowany/C1"
                        elif pl == "B2":
                            hint = " → pick średnio zaawansowany/B2"
                        parts.append(f"- {lang}: {prof}{hint}")

    # Job context
    if job_description:
        # Truncate to avoid token waste
        jd = job_description[:2000]
        parts.append(f"\n## Job description\n{jd}")

    if cv_path:
        parts.append(f"\n## CV file path: {cv_path}")

    return "\n".join(parts)


def _strip_json_fences(text: str) -> str:
    text = text.strip()
    match = re.search(r"```(?:json)?\s*\n?(.*?)```", text, re.DOTALL)
    if match:
        inner = match.group(1).strip()
        if inner:
            return inner
        logger.warning("_strip_json_fences: empty content inside fences, raw: %s", repr(text[:300]))
    return text


async def _call_claude(system: str, user_msg: str, max_retries: int = 2) -> dict:
    """Send prompt to Claude via CLIProxy using tool_use for structured output.

    Fix 1: Uses OpenAI function-calling format (forced tool_choice) to guarantee
           valid JSON schema, eliminating markdown/prose parse failures.
    Fix 3: On parse failure, appends the malformed response as context and retries
           (SWE-agent re-prompt pattern).
    Fix 5: Checks finish_reason on every response (content_filter / length).
    """
    # Fix 1: tool_use payload with forced tool_choice
    tool_def = {
        "type": "function",
        "function": {
            "name": "form_actions",
            "description": "Actions to perform on the current form page",
            "parameters": {
                "type": "object",
                "properties": {
                    "intent": {
                        "type": "string",
                        "enum": ["fill", "submit", "navigate", "dismiss", "done", "error", "stuck"],
                        "description": "What to do with the form",
                    },
                    "actions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string", "enum": ["fill", "select", "check", "click", "upload"]},
                                "index": {"type": "integer"},
                                "selector": {"type": "string"},
                                "action": {"type": "string"},
                                "value": {"type": "string"},
                            },
                        },
                        "description": "List of actions to execute",
                    },
                    "confidence": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                        "description": "Confidence in the actions",
                    },
                    "notes": {
                        "type": "string",
                        "description": "Brief explanation of what you are doing",
                    },
                },
                "required": ["intent", "actions", "confidence"],
            },
        },
    }

    payload: dict = {
        "model": MODEL,
        "max_tokens": 4096,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_msg},
        ],
        "tools": [tool_def],
        "tool_choice": {"type": "function", "function": {"name": "form_actions"}},
    }

    headers = {}
    if CLIPROXY_API_KEY:
        headers["Authorization"] = f"Bearer {CLIPROXY_API_KEY}"

    last_error = None
    raw_text: str = ""
    for attempt in range(1, max_retries + 1):
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.post(CLIPROXY_URL, json=payload, headers=headers)
                resp.raise_for_status()
        except httpx.TimeoutException:
            logger.error("Claude form agent timed out after %ds (attempt %d/%d)", TIMEOUT, attempt, max_retries)
            last_error = "timeout"
            if attempt < max_retries:
                await asyncio.sleep(2)
                continue
            return {"actions": [], "confidence": 0.0, "notes": "timeout"}
        except httpx.HTTPError as exc:
            logger.error("Claude form agent HTTP error: %s (attempt %d/%d)", exc, attempt, max_retries)
            last_error = str(exc)
            if attempt < max_retries:
                await asyncio.sleep(2)
                continue
            return {"actions": [], "confidence": 0.0, "notes": last_error}

        try:
            data = resp.json()

            # Fix 5: check finish_reason on every response
            finish_reason = data.get("choices", [{}])[0].get("finish_reason", "")
            if finish_reason == "content_filter":
                logger.warning("Claude response was filtered (content_filter)")
                return {"actions": [], "confidence": 0.0, "notes": "content_filter - response blocked by safety filter"}
            if finish_reason == "length":
                logger.warning("Claude response truncated (max_tokens hit) -- attempting parse anyway")

            # Fix 1: try tool_calls first (structured output path)
            tool_calls = data.get("choices", [{}])[0].get("message", {}).get("tool_calls")
            if tool_calls:
                args_str = tool_calls[0].get("function", {}).get("arguments", "{}")
                try:
                    return json.loads(args_str)
                except json.JSONDecodeError as exc:
                    logger.warning("tool_call args parse failed (attempt %d/%d): %s", attempt, max_retries, exc)
                    raw_text = args_str
                    # Fall through to re-prompt below

            else:
                # Fallback: content-based parsing (backwards compat when tool_calls absent)
                raw_text = data.get("choices", [{}])[0].get("message", {}).get("content") or ""
                if not raw_text.strip():
                    logger.warning("Claude returned empty content (attempt %d/%d)", attempt, max_retries)
                    last_error = "empty response"
                    if attempt < max_retries:
                        await asyncio.sleep(2)
                        continue
                    return {"actions": [], "confidence": 0.0, "notes": "empty response after retries"}

                cleaned = _strip_json_fences(raw_text)
                try:
                    return json.loads(cleaned)
                except json.JSONDecodeError:
                    pass

                # Fix 2: json_repair fallback
                try:
                    import json_repair  # type: ignore[import]
                    return json_repair.loads(cleaned)
                except Exception:
                    pass

                logger.error(
                    "Failed to parse Claude response (attempt %d/%d) | raw: %s",
                    attempt, max_retries, repr(raw_text[:300]),
                )
                last_error = "parse error: invalid JSON"

            # Fix 3: re-prompt on parse failure
            if attempt < max_retries:
                payload["messages"].append({"role": "assistant", "content": raw_text or ""})
                payload["messages"].append({
                    "role": "user",
                    "content": (
                        "Your response could not be parsed as valid JSON. "
                        "Please return valid JSON matching the form_actions schema."
                    ),
                })
                await asyncio.sleep(2)
                continue

            return {"actions": [], "confidence": 0.0, "notes": last_error or "parse error"}

        except (KeyError, IndexError) as exc:
            logger.error("Unexpected response structure (attempt %d/%d): %s", attempt, max_retries, exc)
            last_error = f"response structure error: {exc}"
            if attempt < max_retries:
                await asyncio.sleep(2)
                continue
            return {"actions": [], "confidence": 0.0, "notes": last_error}

    return {"actions": [], "confidence": 0.0, "notes": last_error or "unknown error"}



# ---------------------------------------------------------------------------
# Action executor
# ---------------------------------------------------------------------------


async def _resolve_selector(page: Page, selector: str):
    """Resolve a selector to a Playwright locator.

    Strategy: semantic locators first (robust), CSS fallback (fragile).
    Accepts CSS selectors, playwright:role:name, or plain field names.
    """
    # Clean the selector — strip "playwright:" prefix, trailing asterisks
    clean = selector
    role_hint = ""
    if selector.startswith("playwright:"):
        parts = selector.split(":", 2)
        if len(parts) == 3:
            role_hint = parts[1]
            clean = parts[2]
    clean = clean.rstrip("*").strip()

    # If it looks like a CSS selector (starts with #, ., [, or contains > / :nth)
    # try CSS first but still fall back to semantic
    is_css = clean.startswith(("#", ".", "[")) or " > " in clean or ":nth" in clean or clean.startswith("input") or clean.startswith("select") or clean.startswith("textarea") or clean.startswith("button")

    if is_css:
        # Try CSS first
        try:
            loc = page.locator(clean).first
            if await loc.count() > 0:
                return loc
        except Exception:
            pass

    # Semantic resolution chain (works regardless of framework)
    for attempt in [
        lambda: page.get_by_label(clean, exact=True).first,
        lambda: page.get_by_label(clean).first,
        lambda: page.get_by_placeholder(clean, exact=True).first,
        lambda: page.get_by_placeholder(clean).first,
        lambda: page.get_by_role(role_hint or "textbox", name=clean, exact=True).first if role_hint or not is_css else None,
        lambda: page.get_by_role(role_hint or "textbox", name=clean).first if role_hint or not is_css else None,
        lambda: page.get_by_role("button", name=clean).first if not is_css else None,
        lambda: page.locator(f"label:has-text(\"{clean}\")").locator("input, textarea, select").first,
        lambda: page.locator(f"text=\"{clean}\"").locator("xpath=following::input[1]"),
    ]:
        try:
            loc = attempt()
            if loc is not None and await loc.count() > 0:
                return loc
        except Exception:
            continue

    # Final CSS fallback (for selectors that are actual CSS)
    if not is_css:
        try:
            loc = page.locator(selector).first
            if await loc.count() > 0:
                return loc
        except Exception:
            pass

    # Return something (will fail at caller with clear error)
    return page.locator(selector).first


async def _execute_fill(page: Page, selector: str, value: str) -> bool:
    """Fill a text input/textarea."""
    value = deslop(value)
    try:
        loc = await _resolve_selector(page, selector)
        if await loc.count() > 0:
            await loc.fill(value, timeout=FILL_TIMEOUT)
            logger.info("Filled %s = %s", selector, str(value)[:50])
            return True
    except Exception as e:
        logger.debug("Direct fill failed for %s: %s", selector, e)

    # Fallback: click + type
    try:
        loc = await _resolve_selector(page, selector)
        if await loc.count() > 0:
            await loc.click(timeout=FILL_TIMEOUT)
            await page.keyboard.press("Control+a")
            await page.keyboard.type(value, delay=20)
            logger.info("Click+type filled %s = %s", selector, str(value)[:50])
            return True
    except Exception as e:
        logger.warning("Fill failed for %s: %s", selector, e)
        return False


async def _execute_select(page: Page, selector: str, value: str) -> bool:
    """Select a dropdown option (native or custom)."""
    # 0. playwright: pseudo-selector — always a custom dropdown (React Select etc)
    if selector.startswith("playwright:"):
        try:
            # Extract the name from playwright:role:name
            pw_name = selector.split(":", 2)[2] if selector.count(":") >= 2 else ""
            # Try get_by_label first (more reliable for React Select)
            loc = page.get_by_label(pw_name, exact=True).first
            if await loc.count() == 0:
                loc = await _resolve_selector(page, selector)
            await loc.click(timeout=FILL_TIMEOUT)
            await page.wait_for_timeout(300)
            # Type to filter
            await page.keyboard.type(value[:30], delay=30)
            await page.wait_for_timeout(500)
            # Pick matching option
            val_lower = value.lower()
            for opt_sel in ["[role='option']", ".selectize-dropdown-content .option", "[class*='option']", "li[id*='option']", "div[id*='option']"]:
                opts = page.locator(f"{opt_sel}:visible")
                count = await opts.count()
                for i in range(count):
                    text = (await opts.nth(i).text_content() or "").strip()
                    if val_lower in text.lower() or text.lower() in val_lower:
                        await opts.nth(i).click(timeout=FILL_TIMEOUT)
                        logger.info("Selected %s = %s (playwright custom)", selector, text)
                        return True
            # If no option found, press Enter (sometimes filter auto-selects)
            await page.keyboard.press("Enter")
            logger.info("Selected %s = %s (playwright enter)", selector, value)
            return True
        except Exception as e:
            logger.warning("Select failed (playwright) %s = %s: %s", selector, value, e)
            return False

    # 0b. Resolve label-based selectors to actual element for native select
    resolved_css = selector
    resolved_loc = None
    try:
        loc = await _resolve_selector(page, selector)
        if await loc.count() > 0:
            resolved_loc = loc
            tag = await loc.evaluate("el => el.tagName")
            if tag == "SELECT":
                # Get a usable CSS selector from the element's id
                el_id = await loc.evaluate("el => el.id")
                if el_id:
                    resolved_css = f"#{el_id}"
    except Exception:
        pass

    # 1. Native select_option (exact)
    try:
        await page.select_option(resolved_css, label=value, timeout=FILL_TIMEOUT)
        logger.info("Selected %s = %s (native exact)", selector, value)
        return True
    except Exception:
        pass

    # 2. Native fuzzy
    try:
        options = await page.locator(f"{resolved_css} option").all_text_contents()
        val_lower = value.lower()
        for opt in options:
            if val_lower in opt.lower() or opt.lower() in val_lower:
                await page.select_option(resolved_css, label=opt, timeout=FILL_TIMEOUT)
                logger.info("Selected %s = %s (native fuzzy)", selector, opt)
                return True
    except Exception:
        pass

    # 3. Custom dropdown: click to open, then pick option
    try:
        loc = resolved_loc if (resolved_loc is not None) else await _resolve_selector(page, selector)
        if await loc.count() == 0:
            loc = await _resolve_selector(page, selector)
        await loc.click(timeout=FILL_TIMEOUT)
        await page.wait_for_timeout(500)

        # Try typing to filter
        await page.keyboard.type(value[:20], delay=30)
        await page.wait_for_timeout(500)

        # Pick from visible options
        val_lower = value.lower()
        for opt_sel in ["[role='option']", ".selectize-dropdown-content .option", "[role='listbox'] li", "li.option", "div[class*='option']", "ul[class*='dropdown'] li", "div[class*='menu'] div[class*='option']"]:
            opts = page.locator(f"{opt_sel}:visible")
            count = await opts.count()
            for i in range(count):
                text = (await opts.nth(i).text_content() or "").strip()
                if val_lower in text.lower() or text.lower() in val_lower:
                    await opts.nth(i).click(timeout=FILL_TIMEOUT)
                    logger.info("Selected %s = %s (custom dropdown)", selector, text)
                    return True
        # If no matching option, try clicking first visible option with matching text via page-wide search
        for global_sel in ["li:visible", "div[role='option']:visible"]:
            opts = page.locator(global_sel)
            count = await opts.count()
            for i in range(min(count, 30)):
                text = (await opts.nth(i).text_content() or "").strip()
                if val_lower in text.lower() or text.lower() in val_lower:
                    await opts.nth(i).click(timeout=FILL_TIMEOUT)
                    logger.info("Selected %s = %s (global option search)", selector, text)
                    return True
    except Exception as e:
        logger.debug("Custom dropdown failed for %s: %s", selector, e)

    logger.warning("Select failed for %s = %s", selector, value)
    return False


async def _execute_check(page: Page, selector: str) -> bool:
    """Check a checkbox."""
    try:
        loc = await _resolve_selector(page, selector)
        if await loc.count() > 0:
            checked = await loc.is_checked()
            if not checked:
                await loc.check(timeout=FILL_TIMEOUT)
            logger.info("Checked %s", selector)
            return True
    except Exception:
        pass

    # Fallback: click
    try:
        loc = await _resolve_selector(page, selector)
        await loc.click(timeout=FILL_TIMEOUT)
        logger.info("Click-checked %s", selector)
        return True
    except Exception:
        pass

    # Fallback: JS force click (bypasses visibility/overlay issues)
    try:
        loc = await _resolve_selector(page, selector)
        if await loc.count() > 0:
            await loc.evaluate("el => el.click()")
            logger.info("JS force-checked %s", selector)
            return True
    except Exception:
        pass

    # Fallback for playwright: selectors — find by text and click parent/label
    if selector.startswith("playwright:"):
        pw_name = selector.split(":", 2)[2] if selector.count(":") >= 2 else ""
        try:
            text_el = page.locator(f"text=\"{pw_name}\"").first
            if await text_el.count() > 0:
                parent = text_el.locator("xpath=ancestor::label[1]")
                if await parent.count() > 0:
                    await parent.evaluate("el => el.click()")
                    logger.info("Check label force-click %s", selector)
                    return True
                await text_el.evaluate("el => el.click()")
                logger.info("Check text force-click %s", selector)
                return True
        except Exception as e:
            logger.warning("Check failed for %s: %s", selector, e)
            return False

    logger.warning("Check failed for %s: all strategies exhausted", selector)
    return False


async def _execute_radio(page: Page, selector: str, value: str) -> bool:
    """Select a radio option by finding the radio with matching label text."""
    # playwright: pseudo-selector — use getByRole or getByLabel
    if selector.startswith("playwright:"):
        pw_name = selector.split(":", 2)[2] if selector.count(":") >= 2 else ""
        # Try getByRole radio with exact name
        try:
            loc = page.get_by_role("radio", name=pw_name, exact=True).first
            if await loc.count() > 0:
                await loc.check(timeout=FILL_TIMEOUT)
                logger.info("Radio (playwright) %s", selector)
                return True
        except Exception:
            pass
        # Try getByLabel
        try:
            loc = page.get_by_label(pw_name, exact=True).first
            if await loc.count() > 0:
                await loc.click(timeout=FILL_TIMEOUT)
                logger.info("Radio label click (playwright) %s", selector)
                return True
        except Exception:
            pass
        # Try JS force click on the resolved radio element
        try:
            loc = page.get_by_role("radio", name=pw_name, exact=True).first
            if await loc.count() > 0:
                await loc.evaluate("el => el.click()")
                logger.info("Radio JS force click (playwright) %s", selector)
                return True
        except Exception:
            pass
        # Try text-based: find the text, then JS click parent label or nearby radio
        try:
            text_el = page.locator(f"text=\"{pw_name}\"").first
            if await text_el.count() > 0:
                # Try parent label via JS (no actionability check)
                parent_label = text_el.locator("xpath=ancestor::label[1]")
                if await parent_label.count() > 0:
                    await parent_label.evaluate("el => el.click()")
                    logger.info("Radio label JS click (playwright) %s", selector)
                    return True
                # Try radio in same container via JS
                parent_div = text_el.locator("xpath=ancestor::div[1]")
                radio_input = parent_div.locator('input[type="radio"]').first
                if await radio_input.count() > 0:
                    await radio_input.evaluate("el => el.click()")
                    logger.info("Radio input JS click (playwright) %s", selector)
                    return True
                # Force click text itself
                await text_el.evaluate("el => el.click()")
                logger.info("Radio text JS click (playwright) %s", selector)
                return True
        except Exception as e:
            logger.warning("Radio failed (playwright) %s: %s", selector, e)
            return False

    # The selector points to the first radio in the group (by name).
    # We need to find the one whose label matches value.
    try:
        # Extract name from selector
        name_match = re.search(r'name="([^"]+)"', selector)
        if name_match:
            name = name_match.group(1)
            radios = page.locator(f'input[name="{name}"]')
            count = await radios.count()
            val_lower = value.lower()
            for i in range(count):
                radio = radios.nth(i)
                radio_id = await radio.get_attribute("id")
                label_text = ""
                if radio_id:
                    label = page.locator(f'label[for="{radio_id}"]').first
                    if await label.count() > 0:
                        label_text = (await label.text_content() or "").strip()
                if not label_text:
                    parent_label = page.locator(f'label:has(input[name="{name}"])').nth(i)
                    if await parent_label.count() > 0:
                        label_text = (await parent_label.text_content() or "").strip()
                if val_lower in label_text.lower() or label_text.lower() in val_lower:
                    await radio.check(timeout=FILL_TIMEOUT)
                    logger.info("Radio %s = %s", name, label_text)
                    return True
    except Exception as e:
        logger.debug("Radio name-based failed: %s", e)

    # Fallback: just click the selector
    try:
        loc = await _resolve_selector(page, selector)
        await loc.check(timeout=FILL_TIMEOUT)
        logger.info("Radio fallback click %s", selector)
        return True
    except Exception as e:
        logger.warning("Radio failed for %s = %s: %s", selector, value, e)
        return False


async def _execute_upload(page: Page, selector: str, file_path: str) -> bool:
    """Upload a file to a file input."""
    if not file_path or not os.path.isfile(file_path):
        logger.warning("Upload skipped — file not found: %s", file_path)
        return False

    # Try direct set_input_files on file input
    try:
        loc = await _resolve_selector(page, selector)
        tag = await loc.evaluate("el => el.tagName")
        inp_type = await loc.evaluate("el => el.type || ''")
        if tag == "INPUT" and inp_type == "file":
            await loc.set_input_files(file_path, timeout=FILL_TIMEOUT)
            logger.info("Uploaded %s to %s", file_path, selector)
            return True
    except Exception:
        pass

    # If selector points to a button/label, find nearby hidden file input
    try:
        loc = await _resolve_selector(page, selector)
        for depth in range(1, 6):
            try:
                container = loc.locator(f"xpath=ancestor::*[{depth}]")
                file_input = container.locator('input[type="file"]').first
                if await file_input.count() > 0:
                    await file_input.set_input_files(file_path, timeout=FILL_TIMEOUT)
                    logger.info("Uploaded %s via ancestor[%d] file input near %s", file_path, depth, selector)
                    return True
            except Exception:
                continue
    except Exception:
        pass

    # Last resort: find any file input on page
    try:
        file_inputs = page.locator('input[type="file"]')
        count = await file_inputs.count()
        for i in range(count):
            inp = file_inputs.nth(i)
            await inp.set_input_files(file_path, timeout=FILL_TIMEOUT)
            logger.info("Uploaded %s to page file input #%d (fallback)", file_path, i)
            return True
    except Exception as e:
        logger.warning("Upload failed for %s: %s", selector, e)
        return False

    logger.warning("Upload: no file input found near %s", selector)
    return False


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

async def claude_fill_form(
    page: Page,
    user_profile: dict,
    user_id: str | None = None,
    job_description: str | None = None,
    cv_path: str | None = None,
) -> dict:
    """Fill a form page using ARIA snapshot + Claude intelligence.

    Drop-in replacement for the extract → map → fill pipeline.

    Returns:
        Dict with filled, failed, skipped, auto_checked counts + details.
    """
    # 1. Get ARIA snapshot
    snapshot = await get_aria_snapshot(page)

    # Count actual form inputs (not buttons/links)
    input_roles = {"textbox", "searchbox", "combobox", "listbox", "spinbutton",
                   "checkbox", "radio", "radiogroup", "switch", "file"}
    actual_inputs = [f for f in snapshot.get("fields", []) if f.get("role") in input_roles]

    if not actual_inputs:
        logger.info("No form input fields found in ARIA snapshot (%d total elements, all buttons/links)", len(snapshot.get("fields", [])))
        # Still ask Claude — it may return a click action to navigate to the actual form
        if snapshot.get("fields"):
            user_msg = _build_user_prompt(snapshot, user_profile, job_description, cv_path)
            result = await _call_claude(_SYSTEM_PROMPT, user_msg)
            actions = result.get("actions", [])
            if actions and any(a.get("action") == "click" for a in actions):
                logger.info("Claude suggests navigation click on buttons-only page")
                # Execute click actions only
                details = []
                for act in actions:
                    if act.get("action") != "click":
                        continue
                    selector = act.get("selector", "")
                    try:
                        loc = await _resolve_selector(page, selector)
                        if await loc.count() > 0:
                            await loc.click(timeout=FILL_TIMEOUT)
                            logger.info("Navigation click: %s", selector)
                            details.append({"selector": selector, "action": "click", "value": act.get("value", ""), "status": "ok"})
                    except Exception as e:
                        logger.warning("Navigation click failed: %s: %s", selector, e)
                        details.append({"selector": selector, "action": "click", "value": act.get("value", ""), "status": "fail"})
                # Wait for page to settle after navigation
                await page.wait_for_timeout(3000)
                return {
                    "filled": 0,
                    "failed": 0,
                    "skipped": 0,
                    "auto_checked": 0,
                    "details": details,
                    "has_fields": False,
                    "navigated": True,
                    "notes": result.get("notes", ""),
                }
        return {
            "filled": 0,
            "failed": 0,
            "skipped": 0,
            "auto_checked": 0,
            "details": [],
            "has_fields": False,
        }

    # 2. Ask Claude what to do
    user_msg = _build_user_prompt(snapshot, user_profile, job_description, cv_path)
    result = await _call_claude(_SYSTEM_PROMPT, user_msg)

    actions = result.get("actions", [])
    confidence = result.get("confidence", 0.0)
    notes = result.get("notes", "")

    logger.info(
        "Claude returned %d actions (confidence=%.2f) %s",
        len(actions),
        confidence,
        f"notes={notes}" if notes else "",
    )

    if not actions:
        return {
            "filled": 0,
            "failed": 0,
            "skipped": 0,
            "auto_checked": 0,
            "details": [],
            "has_fields": True,
            "confidence": confidence,
            "notes": notes,
        }

    # 3. Execute actions
    filled = 0
    failed = 0
    auto_checked = 0
    details = []

    for act in actions:
        selector = act.get("selector", "")
        action_type = act.get("action", "")
        value = act.get("value", "")

        if not selector or not action_type:
            continue

        success = False
        if action_type == "fill":
            success = await _execute_fill(page, selector, value)
        elif action_type == "select":
            success = await _execute_select(page, selector, value)
        elif action_type == "check":
            success = await _execute_check(page, selector)
            if success:
                auto_checked += 1
                details.append({"selector": selector, "action": "check", "status": "ok"})
                continue  # Don't count consent checks as "filled"
        elif action_type == "radio":
            success = await _execute_radio(page, selector, value)
        elif action_type == "upload":
            success = await _execute_upload(page, selector, value)
        elif action_type == "click":
            try:
                loc = await _resolve_selector(page, selector)
                if await loc.count() > 0:
                    await loc.click(timeout=FILL_TIMEOUT)
                    logger.info("Clicked %s", selector)
                    details.append({"selector": selector, "action": "click", "value": "", "status": "ok"})
                    filled += 1
                    continue
            except Exception as e:
                logger.warning("Click failed for %s: %s", selector, e)
                details.append({"selector": selector, "action": "click", "value": "", "status": "fail"})
                failed += 1
                continue
        else:
            logger.warning("Unknown action type: %s", action_type)
            continue

        if success:
            filled += 1
            details.append({"selector": selector, "action": action_type, "value": str(value)[:50], "status": "ok"})
        else:
            failed += 1
            details.append({"selector": selector, "action": action_type, "value": str(value)[:50], "status": "fail"})

    logger.info(
        "Form fill complete: %d filled, %d failed, %d consent checked",
        filled,
        failed,
        auto_checked,
    )

    return {
        "filled": filled,
        "failed": failed,
        "skipped": 0,
        "auto_checked": auto_checked,
        "details": details,
        "has_fields": True,
        "confidence": confidence,
        "notes": notes,
    }
