"""
Vision engine -- screenshot capture + CLIProxy vision call + JSON parsing.

Takes a Playwright page, screenshots it, sends to Claude Sonnet via CLIProxy
to detect all form fields, and returns structured VisionResult.

For long forms: splits full-page screenshot into viewport-sized chunks,
analyzes each separately, merges results with adjusted coordinates.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re

import httpx
from playwright.async_api import Page

from app.vision_types import FormField, VisionResult
from app import llm

logger = logging.getLogger(__name__)

CLIPROXY_URL = llm.chat_completions_url()
CLIPROXY_API_KEY = llm.api_key()
VISION_MODEL = llm.vision_model()
VISION_TIMEOUT = 60

# Max height per chunk before splitting (px). Viewport is typically 1080px.
# Overlap ensures fields at chunk boundaries aren't cut off.
CHUNK_MAX_HEIGHT = 1200
CHUNK_OVERLAP = 200

VISION_PROMPT = """\
Analyze this screenshot of a job application form. Identify every form field visible on the page.

For each field, return a JSON object with these exact keys:
- "field_type": one of "text", "email", "tel", "textarea", "select", "checkbox", "radio", "file", "number", "date"
- "label": the visible label text next to the field (in the original language, e.g., Polish)
- "required": true if the field has an asterisk (*) or "required"/"wymagane" text, false otherwise
- "selector": a CSS selector that would uniquely target this field (prefer id selectors like "#firstName", then name selectors like "input[name='email']", then descriptive selectors)
- "value_hint": what kind of data this field expects in English (e.g., "first name", "last name", "email address", "phone number", "city", "years of experience", "education level", "salary expectation", "message text"). This is used for automated mapping -- be specific.
- "auto_check": true ONLY for RODO/GDPR/data processing consent checkboxes that should be automatically checked. false for all other fields including non-consent checkboxes.
- "options": for select/radio fields only, list of visible option texts. Empty list for other types.
- "coordinates": [x, y] pixel coordinates of the approximate center of the input area
- "group": category hint: "personal" for name/email/phone, "experience" for work history, "education" for degrees, "documents" for file uploads, "preferences" for salary/availability, "consent" for RODO/GDPR checkboxes, "other" for anything else

Return a JSON object with this structure:
{
  "fields": [... array of field objects ...],
  "page_title": "the page/form title if visible",
  "form_count": number of distinct forms on the page,
  "confidence": 0.0 to 1.0 confidence that all fields were detected
}

Return ONLY valid JSON, no explanation text."""


async def capture_screenshot(page: Page) -> bytes:
    """Take a full-page PNG screenshot of the current page."""
    png_bytes = await page.screenshot(full_page=True, type="png")
    logger.info("Screenshot captured: %.1f KB", len(png_bytes) / 1024)
    return png_bytes


def _split_into_chunks(png_bytes: bytes) -> list[tuple[bytes, int]]:
    """Split a full-page PNG into viewport-sized chunks with overlap.
    
    Returns list of (chunk_png_bytes, y_offset) tuples.
    y_offset is the top-edge position of each chunk in the original image.
    """
    try:
        from PIL import Image
    except ImportError:
        logger.warning("Pillow not installed — cannot split screenshot, using full image")
        return [(png_bytes, 0)]

    img = Image.open(io.BytesIO(png_bytes))
    width, height = img.size

    if height <= CHUNK_MAX_HEIGHT:
        return [(png_bytes, 0)]

    chunks: list[tuple[bytes, int]] = []
    y = 0
    while y < height:
        bottom = min(y + CHUNK_MAX_HEIGHT, height)
        chunk = img.crop((0, y, width, bottom))
        buf = io.BytesIO()
        chunk.save(buf, format="PNG")
        chunks.append((buf.getvalue(), y))
        y += CHUNK_MAX_HEIGHT - CHUNK_OVERLAP
        if bottom == height:
            break

    logger.info("Split %dpx tall screenshot into %d chunks (%dpx each, %dpx overlap)",
                height, len(chunks), CHUNK_MAX_HEIGHT, CHUNK_OVERLAP)
    return chunks


def _strip_json_fences(text: str) -> str:
    text = text.strip()
    match = re.search(r"```(?:json)?\s*\n?(.*?)```", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return text


def _parse_fields(raw_fields: list[dict]) -> list[FormField]:
    result: list[FormField] = []
    for fd in raw_fields:
        coords = fd.get("coordinates")
        if isinstance(coords, (list, tuple)) and len(coords) == 2:
            coords = (int(coords[0]), int(coords[1]))
        else:
            coords = None
        result.append(
            FormField(
                field_type=fd.get("field_type", "text"),
                label=fd.get("label", ""),
                required=bool(fd.get("required", False)),
                selector=fd.get("selector", ""),
                value_hint=fd.get("value_hint", ""),
                auto_check=bool(fd.get("auto_check", False)),
                options=fd.get("options", []),
                coordinates=coords,
                group=fd.get("group", ""),
            )
        )
    return result


async def _analyze_single_image(screenshot_b64: str) -> dict:
    """Send a single image to CLIProxy and return raw parsed JSON."""
    payload = {
        "model": VISION_MODEL,
        "max_tokens": 4096,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{screenshot_b64}"},
                    },
                    {"type": "text", "text": VISION_PROMPT},
                ],
            }
        ],
    }

    headers = {}
    if CLIPROXY_API_KEY:
        headers["Authorization"] = f"Bearer {CLIPROXY_API_KEY}"

    try:
        async with httpx.AsyncClient(timeout=VISION_TIMEOUT) as client:
            resp = await client.post(CLIPROXY_URL, json=payload, headers=headers)
            resp.raise_for_status()
    except httpx.TimeoutException:
        logger.error("Vision API timed out after %ds", VISION_TIMEOUT)
        return {}
    except httpx.HTTPError as exc:
        logger.error("Vision API HTTP error: %s", exc)
        return {}
    except Exception:
        logger.exception("Vision API unexpected error")
        return {}

    try:
        data = resp.json()
        raw_text = data["choices"][0]["message"]["content"]
        cleaned = _strip_json_fences(raw_text)
        return json.loads(cleaned)
    except (KeyError, IndexError, json.JSONDecodeError) as exc:
        logger.error("Failed to parse vision response: %s", exc)
        return {}


def _deduplicate_fields(fields: list[FormField]) -> list[FormField]:
    """Remove duplicate fields from merged chunks (overlap region)."""
    seen: dict[str, FormField] = {}
    for f in fields:
        # Key by label + field_type (same field in overlap = same label)
        key = f"{f.label.strip().lower()}|{f.field_type}"
        if key not in seen:
            seen[key] = f
        else:
            # Keep the one with better selector (non-empty preferred)
            existing = seen[key]
            if not existing.selector and f.selector:
                seen[key] = f
    return list(seen.values())


async def analyze_form_fields(screenshot_bytes: bytes) -> VisionResult:
    """Analyze form fields from a full-page screenshot.
    
    For short forms: single vision call.
    For long forms: splits into chunks, analyzes each, merges with coordinate adjustment.
    """
    chunks = _split_into_chunks(screenshot_bytes)

    if len(chunks) == 1:
        # Short form — single call
        b64 = base64.b64encode(chunks[0][0]).decode("ascii")
        parsed = await _analyze_single_image(b64)
        if not parsed:
            return VisionResult(confidence=0.0)

        fields = _parse_fields(parsed.get("fields", []))
        logger.info("Vision detected %d fields, confidence=%.2f",
                     len(fields), parsed.get("confidence", 0.0))
        return VisionResult(
            fields=fields,
            page_title=parsed.get("page_title", ""),
            form_count=parsed.get("form_count", 0),
            confidence=parsed.get("confidence", 0.0),
            raw_response=json.dumps(parsed),
        )

    # Long form — analyze each chunk, merge results
    all_fields: list[FormField] = []
    min_confidence = 1.0
    page_title = ""

    for idx, (chunk_bytes, y_offset) in enumerate(chunks):
        logger.info("Analyzing chunk %d/%d (y_offset=%d)", idx + 1, len(chunks), y_offset)
        b64 = base64.b64encode(chunk_bytes).decode("ascii")
        parsed = await _analyze_single_image(b64)
        if not parsed:
            continue

        chunk_confidence = parsed.get("confidence", 0.0)
        min_confidence = min(min_confidence, chunk_confidence)
        if not page_title:
            page_title = parsed.get("page_title", "")

        # Adjust coordinates: add y_offset to translate chunk-local coords to full-page coords
        for fd in parsed.get("fields", []):
            coords = fd.get("coordinates")
            if isinstance(coords, (list, tuple)) and len(coords) == 2:
                fd["coordinates"] = [coords[0], coords[1] + y_offset]
            all_fields.append(FormField(
                field_type=fd.get("field_type", "text"),
                label=fd.get("label", ""),
                required=bool(fd.get("required", False)),
                selector=fd.get("selector", ""),
                value_hint=fd.get("value_hint", ""),
                auto_check=bool(fd.get("auto_check", False)),
                options=fd.get("options", []),
                coordinates=(int(fd["coordinates"][0]), int(fd["coordinates"][1])) if fd.get("coordinates") else None,
                group=fd.get("group", ""),
            ))

    # Deduplicate fields from overlap regions
    all_fields = _deduplicate_fields(all_fields)

    logger.info("Vision detected %d fields across %d chunks, min_confidence=%.2f",
                 len(all_fields), len(chunks), min_confidence)

    return VisionResult(
        fields=all_fields,
        page_title=page_title,
        form_count=1,
        confidence=min_confidence,
    )
