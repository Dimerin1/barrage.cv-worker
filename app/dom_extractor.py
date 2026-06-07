"""
DOM-based form field extractor — replaces vision-based screenshot analysis.

Extracts all form fields directly from the page DOM via JavaScript.
No vision API calls needed. Handles any form length, any framework.

Returns the same VisionResult/FormField types for drop-in compatibility.
"""

from __future__ import annotations

import logging
import re

from playwright.async_api import Page

from app.vision_types import FormField, VisionResult

logger = logging.getLogger(__name__)

# Consent checkbox patterns (Polish + English)
_CONSENT_PATTERNS = [
    "zgod", "przetwarzanie", "rodo", "dane osobowe", "data processing",
    "consent", "privacy", "ochrona danych", "klauzula", "regulamin",
    "akceptuj", "accept",
]

# JS that extracts all form fields from the DOM
_EXTRACT_JS = r"""
() => {
    const results = [];
    
    function getLabel(el) {
        // 1. aria-label
        if (el.getAttribute('aria-label')) return el.getAttribute('aria-label').trim();
        
        // 2. label[for=id] — skip for radio (gives option label like "Yes", not the question)
        if (el.id && el.type !== 'radio') {
            const label = document.querySelector(`label[for="${el.id}"]`);
            if (label) return label.textContent.trim();
        }
        
        // 3. Parent label — skip for radio (same reason)
        const parentLabel = (el.type !== 'radio') ? el.closest('label') : null;
        if (parentLabel) {
            const clone = parentLabel.cloneNode(true);
            clone.querySelectorAll('input, select, textarea').forEach(c => c.remove());
            const text = clone.textContent.trim();
            if (text) return text;
        }
        
        // 4. fieldset > legend (common for radio/checkbox groups)
        const fieldset = el.closest('fieldset');
        if (fieldset) {
            const legend = fieldset.querySelector('legend');
            if (legend) {
                const text = legend.textContent.trim();
                if (text && text.length < 300) return text;
            }
        }
        
        // 5. Placeholder (before ancestor walk — more reliable for modern React forms)
        if (el.placeholder && el.placeholder.trim()) return el.placeholder.trim();

        // 6. Walk up ancestors looking for question text (erecruiter pattern)
        // Radio/checkbox groups often have question in a parent container
        const isGroup = (el.type === 'radio' || el.type === 'checkbox');
        let ancestor = el.parentElement;
        for (let depth = 0; depth < 8 && ancestor; depth++) {
            // Look for a direct text node or heading/label/span child that precedes the inputs
            for (const child of ancestor.children) {
                // Stop if we hit the input area
                if (child.contains(el)) break;
                const tag = child.tagName;
                if (['LABEL', 'SPAN', 'P', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'STRONG', 'B', 'LEGEND'].includes(tag)) {
                    const text = child.textContent.trim();
                    if (text && text.length > 2 && text.length < 300) return text;
                }
                // Also check DIVs that have mostly text (not deeply nested controls)
                if (tag === 'DIV' && child.querySelectorAll('input, select, textarea').length === 0) {
                    const text = child.textContent.trim();
                    if (text && text.length > 2 && text.length < 300) return text;
                }
            }
            // Also check aria-label on container
            if (ancestor.getAttribute('aria-label')) {
                const text = ancestor.getAttribute('aria-label').trim();
                if (text && text.length > 2) return text;
            }
            // Check data-question or data-label attributes
            for (const attr of ['data-question', 'data-label', 'data-title']) {
                const val = ancestor.getAttribute(attr);
                if (val && val.trim().length > 2) return val.trim();
            }
            ancestor = ancestor.parentElement;
        }
        
        // 7. Previous sibling or nearby text
        let prev = el.previousElementSibling;
        while (prev) {
            if (['LABEL', 'SPAN', 'DIV', 'P', 'STRONG', 'B'].includes(prev.tagName)) {
                const text = prev.textContent.trim();
                if (text && text.length > 2 && text.length < 300) return text;
            }
            prev = prev.previousElementSibling;
        }
        
        // 8. Name attribute as fallback
        if (el.name) return el.name.replace(/([A-Z])/g, ' $1').replace(/[_-]/g, ' ').trim();
        
        return '';
    }
    
    function getSelector(el) {
        if (el.id) return '#' + CSS.escape(el.id);
        if (el.name) return el.tagName.toLowerCase() + '[name="' + el.name + '"]';
        // For inputs: try type attribute (especially useful for file inputs)
        if (el.tagName === 'INPUT' && el.type) {
            const sameType = document.querySelectorAll('input[type="' + el.type + '"]');
            if (sameType.length === 1) return 'input[type="' + el.type + '"]';
        }
        // Try data-name attribute (common in CF7/codedropz plugins)
        if (el.dataset.name) return el.tagName.toLowerCase() + '[data-name="' + el.dataset.name + '"]';
        // Fallback: nth-of-type
        const parent = el.parentElement;
        if (parent) {
            const siblings = Array.from(parent.querySelectorAll(el.tagName));
            const idx = siblings.indexOf(el);
            if (idx >= 0) {
                const parentSel = parent.id ? '#' + CSS.escape(parent.id) : parent.tagName.toLowerCase();
                return parentSel + ' > ' + el.tagName.toLowerCase() + ':nth-of-type(' + (idx + 1) + ')';
            }
        }
        return el.tagName.toLowerCase();
    }
    
    function getCoords(el) {
        const rect = el.getBoundingClientRect();
        if (rect.width === 0 && rect.height === 0) return null;
        return [
            Math.round(rect.left + rect.width / 2),
            Math.round(rect.top + rect.height / 2 + window.scrollY)
        ];
    }
    
    function isRequired(el) {
        if (el.required) return true;
        if (el.getAttribute('aria-required') === 'true') return true;
        // Check label for asterisk
        const label = getLabel(el);
        if (label.includes('*')) return true;
        // Check for 'wymagane' text near the field
        const parent = el.closest('.form-group, .field, .form-field, fieldset, div');
        if (parent) {
            const text = parent.textContent.toLowerCase();
            if (text.includes('wymagane') || text.includes('required')) return true;
        }
        return false;
    }
    
    function getFieldType(el) {
        if (el.tagName === 'SELECT') return 'select';
        if (el.tagName === 'TEXTAREA') return 'textarea';
        const type = (el.type || 'text').toLowerCase();

        // Detect custom dropdown wrappers (selectize, react-select, etc.)
        if (type === 'text' || type === 'search' || !el.type) {
            // selectize.js: input inside .selectize-input, or ID ends with -selectized
            if (el.closest('.selectize-input') || (el.id && el.id.endsWith('-selectized'))) {
                return 'custom_dropdown';
            }
            // react-select: input inside react-select control (NOT Bootstrap .form-control)
            const reactControl = el.closest('[class*="-control"]');
            if (reactControl && reactControl !== el && !reactControl.classList.contains('form-control')
                && reactControl.closest('[class*="-container"]')) {
                return 'custom_dropdown';
            }
            // Generic: input with role=combobox or inside role=combobox container
            if (el.getAttribute('role') === 'combobox' || el.closest('[role="combobox"]')) {
                return 'custom_dropdown';
            }
            // Teamtailor / generic: input inside a wrapper with "select" in class + listbox nearby
            const wrapper = el.closest('[class*="select"]');
            if (wrapper && (wrapper.querySelector('[role="listbox"]') || wrapper.querySelector('[role="option"]'))) {
                return 'custom_dropdown';
            }
        }

        if (['text', 'email', 'tel', 'number', 'date', 'url', 'password'].includes(type)) return type;
        if (type === 'checkbox') return 'checkbox';
        if (type === 'radio') return 'radio';
        if (type === 'file') return 'file';
        return 'text';
    }
    
    function getOptions(el) {
        if (el.tagName === 'SELECT') {
            return Array.from(el.options)
                .map(o => o.text.trim())
                .filter(t => t && t !== '---' && t !== 'Wybierz' && t !== 'Select');
        }
        // For radio groups: find all radios with same name
        if (el.type === 'radio' && el.name) {
            return Array.from(document.querySelectorAll(`input[name="${el.name}"]`))
                .map(r => {
                    // 1. label[for=id]
                    if (r.id) {
                        const lbl = document.querySelector(`label[for="${r.id}"]`);
                        if (lbl) {
                            const clone = lbl.cloneNode(true);
                            clone.querySelectorAll('input').forEach(c => c.remove());
                            const text = clone.textContent.trim();
                            if (text) return text;
                        }
                    }
                    // 2. Wrapping parent <label>
                    const parentLabel = r.closest('label');
                    if (parentLabel) {
                        const clone = parentLabel.cloneNode(true);
                        clone.querySelectorAll('input').forEach(c => c.remove());
                        const text = clone.textContent.trim();
                        if (text) return text;
                    }
                    // 3. Next sibling text node or element
                    let next = r.nextSibling;
                    while (next) {
                        if (next.nodeType === 3) { // text node
                            const text = next.textContent.trim();
                            if (text) return text;
                        }
                        if (next.nodeType === 1) { // element
                            const text = next.textContent.trim();
                            if (text && text.length < 200) return text;
                            break;
                        }
                        next = next.nextSibling;
                    }
                    // 4. aria-label on the radio itself
                    if (r.getAttribute('aria-label')) return r.getAttribute('aria-label').trim();
                    // 5. title attribute
                    if (r.title) return r.title.trim();
                    // 6. Fallback to value only if it looks like text (not just a number)
                    if (r.value && !/^\d+$/.test(r.value)) return r.value;
                    return '';
                })
                .filter(t => t);
        }
        // Custom dropdown options: selectize.js
        const selectizeInput = el.closest('.selectize-input');
        if (selectizeInput) {
            const selectizeControl = selectizeInput.closest('.selectize-control');
            if (selectizeControl) {
                const opts = selectizeControl.querySelectorAll('.selectize-dropdown-content .option, .selectize-dropdown-content [data-value]');
                if (opts.length > 0) {
                    return Array.from(opts).map(o => o.textContent.trim()).filter(t => t);
                }
            }
            // If dropdown not open, try to get options from the original hidden select
            const wrapper = selectizeInput.closest('.selectize-control');
            if (wrapper) {
                const origSelect = wrapper.previousElementSibling;
                if (origSelect && origSelect.tagName === 'SELECT') {
                    return Array.from(origSelect.options)
                        .map(o => o.text.trim())
                        .filter(t => t && t !== '---' && t !== 'Wybierz' && t !== 'Select');
                }
            }
        }

        // Custom dropdown options: react-select
        const reactControl = el.closest('[class*="-control"]');
        if (reactControl) {
            const container = reactControl.closest('[class*="-container"]');
            if (container) {
                const opts = container.querySelectorAll('[class*="-option"]');
                if (opts.length > 0) {
                    return Array.from(opts).map(o => o.textContent.trim()).filter(t => t);
                }
            }
        }

        // Custom dropdown: role=listbox options
        const combobox = el.closest('[role="combobox"]') || el;
        const listboxId = combobox.getAttribute('aria-owns') || combobox.getAttribute('aria-controls');
        if (listboxId) {
            const listbox = document.getElementById(listboxId);
            if (listbox) {
                const opts = listbox.querySelectorAll('[role="option"]');
                if (opts.length > 0) {
                    return Array.from(opts).map(o => o.textContent.trim()).filter(t => t);
                }
            }
        }

        return [];
    }

        // Collect all form elements
    const inputs = document.querySelectorAll('input, select, textarea');
    const seenRadioGroups = new Set();
    
    // Track selectized <select> elements — these are hidden and replaced by custom_dropdown inputs
    const _selectizedOriginals = new Set();
    document.querySelectorAll('.selectize-control').forEach(ctrl => {
        const origSelect = ctrl.parentElement ? ctrl.parentElement.querySelector('select') : null;
        if (origSelect) _selectizedOriginals.add(origSelect);
    });
    
    // Cookie/consent banner selectors — elements inside these are NOT application form fields
    const _bannerSelectors = [
        '#cmplz-cookiebanner-container', '.cmplz-cookiebanner', '[id*="cookie-banner"]',
        '[id*="cookie-consent"]', '[class*="cookie-banner"]', '[class*="cookie-consent"]',
        '[id*="gdpr"]', '[class*="gdpr"]', '.cc-window', '#onetrust-consent-sdk',
        '[id*="CookieConsent"]', '[class*="CookieConsent"]', '[role="dialog"][aria-label*="cookie" i]',
        '[role="dialog"][aria-label*="consent" i]',
    ];
    const _isBannerEl = (el) => _bannerSelectors.some(sel => el.closest(sel));
    
    for (const el of inputs) {
        // Skip elements inside cookie/consent banners
        if (_isBannerEl(el)) continue;
        
        // Skip original <select> elements that have been selectized (hidden, replaced by custom_dropdown input)
        if (_selectizedOriginals.has(el)) continue;
        
        // Skip hidden, submit, button, image inputs
        const type = (el.type || '').toLowerCase();
        if (['hidden', 'submit', 'button', 'image', 'reset'].includes(type)) continue;
        
        // Skip invisible elements (but include off-screen checkboxes — common for styled ones)
        // Also include custom dropdown inputs (selectize inputs are often 0x0)
        const rect = el.getBoundingClientRect();
        const isCustomDropdownInput = el.closest('.selectize-input')
            || (el.id && el.id.endsWith('-selectized'))
            || (el.closest('[class*="-control"]') && el.closest('[class*="-container"]'))
            || el.getAttribute('role') === 'combobox'
            || el.closest('[role="combobox"]');
        if (type !== 'checkbox' && type !== 'radio' && type !== 'file' && !isCustomDropdownInput) {
            if (rect.width === 0 && rect.height === 0) {
                // Check if it has a visible label (styled checkbox pattern)
                const label = el.id ? document.querySelector(`label[for="${el.id}"]`) : null;
                if (!label || label.getBoundingClientRect().width === 0) continue;
            }
        }
        
        // Deduplicate radio groups — only process first radio per name
        if (type === 'radio') {
            if (seenRadioGroups.has(el.name)) continue;
            seenRadioGroups.add(el.name);
        }
        
        // Skip file inputs that already have files attached
        if (type === 'file') {
            if (el.files && el.files.length > 0) continue;
            // Also check for "Change file" / "Zmień plik" pattern — CV already uploaded
            const parentText = (el.parentElement?.textContent || '').toLowerCase();
            if (parentText.includes('zmień plik') || parentText.includes('change file') || parentText.includes('.pdf')) continue;
        }
        
        const label = getLabel(el);
        const fieldType = getFieldType(el);
        let coords = getCoords(el);
        
        // For custom dropdowns, find the clickable wrapper element for coordinates
        let dropdownWrapper = null;
        if (fieldType === 'custom_dropdown') {
            // selectize: click the .selectize-input div
            const selInput = el.closest('.selectize-input');
            if (selInput) {
                dropdownWrapper = getSelector(selInput) || null;
                const wRect = selInput.getBoundingClientRect();
                if (wRect.width > 0 && wRect.height > 0) {
                    coords = [Math.round(wRect.left + wRect.width/2), Math.round(wRect.top + wRect.height/2 + window.scrollY)];
                }
            }
            // react-select: click the control div
            if (!dropdownWrapper) {
                const rc = el.closest('[class*="-control"]');
                if (rc) {
                    dropdownWrapper = getSelector(rc) || null;
                    const wRect = rc.getBoundingClientRect();
                    if (wRect.width > 0 && wRect.height > 0) {
                        coords = [Math.round(wRect.left + wRect.width/2), Math.round(wRect.top + wRect.height/2 + window.scrollY)];
                    }
                }
            }
        }

        results.push({
            field_type: fieldType,
            label: label,
            required: isRequired(el),
            selector: getSelector(el),
            value_hint: '',
            auto_check: false,
            options: getOptions(el),
            coordinates: coords,
            group: '',
            name: el.name || '',
            tag: el.tagName.toLowerCase(),
            dropdown_wrapper: dropdownWrapper,
        });
    }
    
    return {
        fields: results,
        page_title: document.title || '',
        form_count: document.querySelectorAll('form').length || 1,
        url: location.href,
    };
}
"""


def _classify_field(field_data: dict) -> dict:
    """Add value_hint, auto_check, and group based on label/name analysis."""
    label = (field_data.get("label") or "").lower()
    name = (field_data.get("name") or "").lower()
    ftype = field_data.get("field_type", "text")
    combined = f"{label} {name}"

    # Value hint mapping
    hint = ""
    group = "other"

    if any(k in combined for k in ["imię i nazwisko", "full name", "name and surname"]):
        hint, group = "full name", "personal"
    elif any(k in combined for k in ["imię", "imie", "first name", "firstname", "fname"]) and "nazwisko" not in combined:
        hint, group = "first name", "personal"
    elif any(k in combined for k in ["nazwisko", "last name", "lastname", "surname", "lname"]):
        hint, group = "last name", "personal"
    elif any(k in combined for k in ["e-mail", "email", "mail", "adres e"]):
        hint, group = "email address", "personal"
    elif any(k in combined for k in ["telefon", "phone", "tel", "mobile", "numer tel"]):
        hint, group = "phone number", "personal"
    elif any(k in combined for k in ["relokacj", "relocat", "przeprowadzk"]):
        hint, group = "relocation willingness", "preferences"
    elif any(k in combined for k in ["miasto", "city", "lokalizacja", "location", "miejscowo"]):
        hint, group = "city", "personal"
    elif any(k in combined for k in ["linkedin"]):
        hint, group = "linkedin url", "personal"
    elif any(k in combined for k in ["wynagrodz", "salary", "finansow", "stawk", "rate", "zarobk"]):
        hint, group = "salary expectation", "preferences"
    elif any(k in combined for k in ["doświadcz", "doswiadcz", "experience", "staż", "staz", "lat pracy"]):
        hint, group = "years of experience", "experience"
    elif any(k in combined for k in ["wykształc", "wyksztalc", "education", "studia"]):
        hint, group = "education level", "education"
    elif any(k in combined for k in ["dostępno", "dostepno", "start date", "rozpocz", "kiedy moż", "availability", "notice"]):
        hint, group = "availability", "preferences"
    elif any(k in combined for k in ["cv", "resume", "życiorys", "zyciorys"]):
        hint, group = "resume file", "documents"
    elif any(k in combined for k in ["portfolio", "website", "strona", "github"]):
        hint, group = "portfolio url", "personal"
    elif any(k in combined for k in ["język", "jezyk", "language skill", "angielski", "english language"]):
        hint, group = "language skills", "personal"
    elif any(k in combined for k in ["skąd", "skad", "how did you", "source", "dowiedział"]):
        hint, group = "job source", "other"
    elif any(k in combined for k in ["b2b", "kontrakt", "contract", "umow"]):
        hint, group = "contract type preference", "preferences"
    elif any(k in combined for k in ["rozmow", "interview", "kontakt", "sposób"]):
        hint, group = "interview preference", "preferences"

    # Auto-check detection for consent checkboxes and consent radios
    auto_check = False
    if ftype == "checkbox":
        if any(pat in label for pat in _CONSENT_PATTERNS):
            auto_check = True
            group = "consent"
    # For radio fields with "consent" in label text, auto-check "yes" variant
    if ftype == "radio":
        if any(pat in label for pat in _CONSENT_PATTERNS) and any(w in label for w in ["yes", "tak"]):
            auto_check = True
            group = "consent"

    field_data["value_hint"] = hint
    field_data["auto_check"] = auto_check
    field_data["group"] = group
    return field_data


async def extract_form_fields(page: Page) -> VisionResult:
    """Extract all form fields from the page DOM.

    Drop-in replacement for vision_engine.analyze_form_fields().
    No screenshots, no vision API calls.
    """
    try:
        raw = await page.evaluate(_EXTRACT_JS)
    except Exception:
        logger.exception("DOM extraction JS failed")
        return VisionResult(confidence=0.0)

    raw_fields = raw.get("fields", [])
    if not raw_fields:
        logger.warning("No form fields found in DOM")
        return VisionResult(
            page_title=raw.get("page_title", ""),
            form_count=raw.get("form_count", 0),
            confidence=0.0,
        )

    # Classify each field (add value_hint, auto_check, group)
    classified = [_classify_field(fd) for fd in raw_fields]

    # Convert to FormField objects
    fields: list[FormField] = []
    for fd in classified:
        coords = fd.get("coordinates")
        if isinstance(coords, (list, tuple)) and len(coords) == 2:
            coords = (int(coords[0]), int(coords[1]))
        else:
            coords = None

        fields.append(FormField(
            field_type=fd.get("field_type", "text"),
            label=fd.get("label", ""),
            required=fd.get("required", False),
            selector=fd.get("selector", ""),
            value_hint=fd.get("value_hint", ""),
            auto_check=fd.get("auto_check", False),
            options=fd.get("options", []),
            coordinates=coords,
            group=fd.get("group", ""),
            dropdown_wrapper=fd.get("dropdown_wrapper"),
        ))

    logger.info(
        "DOM extracted %d fields (%d required, %d auto_check) from %s",
        len(fields),
        sum(1 for f in fields if f.required),
        sum(1 for f in fields if f.auto_check),
        raw.get("page_title", "unknown"),
    )

    return VisionResult(
        fields=fields,
        page_title=raw.get("page_title", ""),
        form_count=raw.get("form_count", 0),
        confidence=1.0,  # DOM is ground truth
    )
