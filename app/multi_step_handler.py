"""Claude-driven form orchestrator (v2 — index-based, strategy cascades).

Claude returns field indices (not selectors). Executor uses strategy cascades
with post-action verification. No hardcoded heuristics.

Loop: snapshot → Claude decides → execute → verify → repeat
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import hashlib
import time

from playwright.async_api import Page

from app.claude_form_agent import (
    get_aria_snapshot,
    _call_claude,
)
from app.action_executor import execute_action
from app.captcha import solve_recaptcha

logger = logging.getLogger(__name__)

from app.config import screenshots_dir
SCREENSHOT_DIR = screenshots_dir()
MAX_STEPS = 30
FILL_TIMEOUT = 5000


async def _save_debug_screenshot(page, label: str) -> str:
    os.makedirs(SCREENSHOT_DIR, exist_ok=True)
    ts = int(time.time())
    safe = label.replace("/", "_").replace(" ", "_")[:60]
    path = f"{SCREENSHOT_DIR}/{ts}_{safe}.png"
    try:
        await page.screenshot(path=path, full_page=True)
    except Exception:
        path = ""
    return path


# ── Orchestrator system prompt ──────────────────────────────────────────

ORCHESTRATOR_PROMPT = """\
You are a browser agent filling job application forms. You see numbered interactive elements on a page.

Your goal: dismiss popups → explore/navigate to the application form → fill all fields → submit → confirm success.

Intents:
- "dismiss": Cookie banners, popups, overlays blocking the page. Click Accept/Close/OK.
- "explore": You landed on a page that is NOT a form yet. Classify what you see:
  * Company careers/jobs page → look for links containing: apply, aplikuj, career, karriere, rekrutacja, formularz, bewerbung, submit application, join us
  * Job detail page → find the Apply/Aplikuj button
  * Search results → find the specific job listing
  * Click the most promising link to get closer to the actual application form.
- "navigate": You can see a direct Apply/Aplikuj/Submit button. Click it.
- "fill": Form visible with input fields. Fill empty fields from the candidate profile.
- "submit": All required fields filled. Click the submit/send/wyslij/aplikuj button.
- "done": Confirmation page visible (thank you / dziękujemy / submitted / application received).
- "error": Validation errors visible after submit attempt. Fix the flagged fields, then submit again.
- "captcha": You see a CAPTCHA challenge (reCAPTCHA, hCaptcha, image puzzle). Return this intent — the system will solve it automatically. Do NOT report stuck for CAPTCHAs.
- "stuck": Cannot proceed. ONLY use this for: login/account creation walls, page completely empty, or site is clearly not a job application.

CRITICAL RULES:
1. dismiss popups FIRST → then explore/navigate → fill → submit → verify done.
2. If you are NOT on a form page, use "explore" to navigate closer. Do NOT report stuck just because you don't see form fields yet.
3. Return element INDEX numbers, not CSS selectors.
4. If a field in "Previous steps" shows "FAILED" twice or is in "Skipped fields", SKIP IT and move on to other fields or submit.
5. If all visible required fields are filled, submit immediately. Do not keep looking for more fields.
6. If you see a CAPTCHA, return intent "captcha" — never "stuck".

Field filling rules:
- Fill empty required fields from the candidate profile. Skip fields that already have correct values.
- Checkboxes (especially consent/RODO/GDPR): always check them.
- Dropdowns: use "select" action with the option text.
- Radio buttons: use "radio" action with the option text.
- File uploads: use "upload" action with value "CV_PATH".
- Keyboard: use "press" action with value "Enter", "Tab", "Escape", or "ArrowDown". Use this to advance wizard/multi-step forms that require Enter key instead of button clicks.
- Salary: if SALARY OVERRIDE section exists, use job brackets midpoint. Otherwise convert profile yearly salary (monthly = /12, hourly = /2016). Match the form's format (net/gross, hourly/monthly/yearly).
- Notice period 0 = "od zaraz" / "immediately" / "Available immediately".
- Phone: use 9 digits only (666528397). If form auto-adds +48 prefix and shows truncated, the value IS correct — move on.
- Check "Previous steps" for results. If a field shows "VERIFIED OK", skip it. If "FAILED" twice, skip it and submit anyway.

Return JSON:
{
  "intent": "dismiss|explore|navigate|fill|submit|done|error|captcha|stuck",
  "actions": [{"index": 3, "action": "fill|select|check|radio|upload|click|press", "value": "..."}],
  "confidence": 0.0-1.0,
  "notes": "brief reasoning"
}

Return ONLY valid JSON."""


async def _execute_actions(page: Page, actions: list[dict], cv_path: str = "", fields: list[dict] = None) -> dict:
    """Execute actions using the strategy-cascade executor. Returns fill/fail counts."""
    filled = 0
    failed = 0
    details = []

    # Build index → field name map for answers display
    idx_to_name = {}
    if fields:
        for f in fields:
            idx = f.get("index")
            if idx is not None:
                idx_to_name[idx] = f.get("name", f"field_{idx}")

    for act in actions:
        index = act.get("index")
        action_type = act.get("action", "")
        value = act.get("value", "")

        # Backwards compat: if Claude returns selector instead of index, log warning
        if index is None and "selector" in act:
            logger.warning("Claude returned selector instead of index — falling back")
            # Can't use new executor without index, skip
            details.append({"index": "?", "action": action_type, "value": str(value)[:50], "status": "skip"})
            failed += 1
            continue

        if index is None:
            continue

        success = await execute_action(page, int(index), action_type, str(value), cv_path)

        status = "ok" if success else "fail"
        label = idx_to_name.get(index, f"field_{index}")
        details.append({"index": index, "label": label, "action": action_type, "value": str(value)[:50], "status": status})
        if success:
            filled += 1
        else:
            failed += 1

    return {"filled": filled, "failed": failed, "details": details}


def _build_orchestrator_prompt(snapshot: dict, user_profile: dict, job_description: str = "",
                                cv_path: str = "", step_history: list[str] = None, salary_brackets: str = "") -> str:
    """Build the user message for the orchestrator — index-based."""
    parts = []

    # Page context
    parts.append(f"## Page\nURL: {snapshot.get('url', '?')}")
    parts.append(f"Title: {snapshot.get('title', '?')}")

    # Step history with execution results
    if step_history:
        parts.append(f"\n## Previous steps\n" + "\n".join(step_history[-5:]))

    # ARIA fields — indexed format, capped at 50 most relevant
    all_fields = snapshot.get("fields", [])
    # Prioritize: form inputs > checkboxes > buttons > links
    priority = {"textbox": 0, "combobox": 0, "file": 0, "checkbox": 1, "radio": 1, "button": 2, "link": 3}
    fields = sorted(all_fields, key=lambda f: priority.get(f.get("role", ""), 2))[:50]
    parts.append(f"\n## Interactive elements ({len(fields)} shown, {len(all_fields)} total)")
    for field in fields:
        idx = field.get("index", "?")
        line = f"[{idx}] {field.get('role', '?')}"
        name = field.get("name", "")
        if name:
            line += f" \"{name}\""
        if field.get("required"):
            line += " REQUIRED"
        if field.get("inputType"):
            line += f" type={field['inputType']}"
        if field.get("options"):
            opts = [o["text"] for o in field["options"][:15]]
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
    skip_keys = {"password", "hashed_password", "encryption_key", "api_key"}
    for key, val in user_profile.items():
        if key.lower() in skip_keys or val is None or str(val).strip() == "":
            continue
        parts.append(f"- {key}: {val}")

    if job_description:
        parts.append(f"\n## Job description\n{job_description[:2000]}")

    if salary_brackets:
        parts.append(f"\n## SALARY OVERRIDE (from job listing — USE THIS instead of profile salary)")
        parts.append(f"Job brackets: {salary_brackets}")
        parts.append("RULES: Calculate midpoint of range. Convert if form asks different format than brackets.")
        parts.append("Examples:")
        parts.append("  - Brackets '110-120 zł net/hr B2B', form asks hourly rate → 115")
        parts.append("  - Brackets '110-120 zł net/hr B2B', form asks monthly → 115 × 168 = 19320")
        parts.append("  - Brackets '110-120 zł net/hr B2B', form asks yearly → 115 × 2016 = 231840")
        parts.append("  - Brackets '20000-25000 zł gross/month', form asks monthly gross → 22500")
        parts.append("  - Brackets '20000-25000 zł gross/month', form asks hourly → 22500 / 168 ≈ 134")

    if cv_path:
        parts.append(f"\n## CV file path (use value CV_PATH for upload actions): {cv_path}")

    if snapshot.get("headings"):
        parts.append(f"\n## Visible headings: {', '.join(snapshot['headings'][:5])}")

    if snapshot.get("visibleMessages"):
        parts.append(f"\n## Visible alerts/messages on page:")
        for msg in snapshot["visibleMessages"][:10]:
            parts.append(f"  - {msg}")

    return "\n".join(parts)


async def handle_multi_step_form(
    page: Page,
    user_profile: dict,
    user_id: int | None = None,
    job_description: str = "",
    cv_path: str | None = None,
) -> dict:
    """Claude-driven form orchestrator (v3 — robust).

    Loop: snapshot → Claude decides → execute with strategy cascades → verify → repeat
    Features: progress-based circuit breaker, field skip after 2 failures,
    captcha auto-solve, explore/navigate intelligence.
    """
    all_details = []
    total_filled = 0
    total_failed = 0
    submitted = False
    step_history = []

    # Auto-accept JS dialogs (eRecruiter confirm() etc)
    def _handle_dialog(dialog):
        logger.info("Auto-accepting JS dialog: %s", dialog.message[:100])
        asyncio.ensure_future(dialog.accept())
    page.on("dialog", _handle_dialog)

    _action_hashes: list[str] = []
    _field_fail_counts: dict[int, int] = {}  # index → consecutive fail count
    _skipped_fields: list[int] = []  # indices we gave up on
    _no_progress_streak = 0  # consecutive steps with zero new fills
    _last_total_filled = 0

    # -- PageFingerprint stagnation tracking (Browser Use pattern) --
    _last_fingerprint = None  # type: tuple | None
    _consecutive_stagnant = 0


    for step in range(MAX_STEPS):
        logger.info("Claude orchestrator: step %d/%d, URL: %s", step + 1, MAX_STEPS, page.url[:100])
        await _save_debug_screenshot(page, f"step{step+1}_before")

        # ── Progress-based circuit breaker (Fix 2) ──
        if total_filled == _last_total_filled:
            _no_progress_streak += 1
        else:
            _no_progress_streak = 0
            _last_total_filled = total_filled

        if _no_progress_streak >= 6 and total_filled > 0:
            logger.warning("Circuit breaker: %d steps with no new fills (total filled: %d) — forcing submit",
                          _no_progress_streak, total_filled)
            step_history.append(
                f"SYSTEM: No progress for {_no_progress_streak} steps. "
                f"{total_filled} fields filled. Attempting submit with what we have."
            )
            # Try to find and click a submit button
            snapshot = await get_aria_snapshot(page)
            submit_msg = _build_orchestrator_prompt(snapshot, user_profile, job_description, cv_path or "", step_history, getattr(page.context, "_pracuj_salary_brackets", ""))
            submit_msg += "\n\nSYSTEM OVERRIDE: Submit the form NOW with whatever fields are filled. Click the submit/send/wyslij/aplikuj button immediately."
            result = await _call_claude(ORCHESTRATOR_PROMPT, submit_msg)
            if result.get("actions"):
                await _execute_actions(page, result["actions"], cv_path or "", snapshot.get("fields", []))
                await page.wait_for_timeout(3000)
                # Check if we landed on confirmation
                post_snap = await get_aria_snapshot(page)
                post_msg = _build_orchestrator_prompt(post_snap, user_profile, job_description, cv_path or "", step_history, "")
                post_result = await _call_claude(ORCHESTRATOR_PROMPT, post_msg)
                if post_result.get("intent") == "done":
                    submitted = True
            break

        # -- Auto-escalation: press Enter when page stuck for 4+ steps --
        if _consecutive_stagnant >= 4:
            logger.warning(
                "Stagnation auto-escalation (step %d): pressing Enter after %d identical pages",
                step + 1, _consecutive_stagnant,
            )
            try:
                await page.keyboard.press("Enter")
                await page.wait_for_timeout(1500)
            except Exception as _esc_err:
                logger.debug("Auto-escalation Enter failed: %s", _esc_err)

        # 1. Take snapshot (injects data-fillindex into elements)
        snapshot = await get_aria_snapshot(page)
        logger.info("Snapshot: %d elements on %s", len(snapshot.get("fields", [])), snapshot.get("url", "?")[:60])

        # 2. Build prompt — include skipped fields info
        user_msg = _build_orchestrator_prompt(snapshot, user_profile, job_description, cv_path or "", step_history, getattr(page.context, "_pracuj_salary_brackets", ""))
        if _skipped_fields:
            user_msg += f"\n\n## Skipped fields (do NOT retry these)\nIndices: {_skipped_fields}"

        result = await _call_claude(ORCHESTRATOR_PROMPT, user_msg)

        intent = result.get("intent", "stuck")
        actions = result.get("actions", [])
        notes = result.get("notes", "")
        confidence = result.get("confidence", 0.0)

        logger.info("Claude intent=%s, %d actions, conf=%.2f, notes=%s",
                     intent, len(actions), confidence, notes[:100])

        step_summary = f"Step {step+1}: intent={intent}, {len(actions)} actions. {notes[:80]}"

        # 3. Handle intents

        if intent == "done":
            logger.info("Claude says done — form submitted successfully")
            submitted = True
            step_history.append(step_summary)
            break

        if intent == "stuck":
            # Parse errors are retriable
            if "parse error" in notes or "empty response" in notes or "timeout" in notes:
                logger.warning("Claude transient failure (step %d): %s — will retry", step + 1, notes)
                step_history.append(step_summary)
                continue
            logger.warning("Claude says stuck: %s", notes)
            step_history.append(step_summary)
            break

        # ── Fix 4: CAPTCHA auto-solve ──
        if intent == "captcha":
            logger.info("CAPTCHA detected — attempting auto-solve via 2captcha")
            step_history.append(step_summary)
            try:
                solved = await solve_recaptcha(page)
                if solved:
                    logger.info("CAPTCHA solved successfully — continuing")
                    step_history.append("Step: CAPTCHA solved automatically via 2captcha")
                    await page.wait_for_timeout(2000)
                else:
                    logger.warning("CAPTCHA solve failed — continuing anyway (may need manual)")
                    step_history.append("Step: CAPTCHA solve attempted but failed — continuing")
            except Exception as e:
                logger.error("CAPTCHA solve error: %s", e)
                step_history.append(f"Step: CAPTCHA solve error: {str(e)[:80]}")
            continue

        if intent in ("fill", "explore", "navigate", "dismiss", "submit", "error"):
            if actions:
                # ── Fix 2: Filter out skipped fields before executing ──
                actions = [a for a in actions if a.get("index") not in _skipped_fields]

                exec_result = await _execute_actions(page, actions, cv_path or "", snapshot.get("fields", []))
                total_filled += exec_result["filled"]
                total_failed += exec_result["failed"]
                all_details.extend(exec_result["details"])

                # Build detailed execution report for Claude
                action_lines = []
                for d in exec_result["details"]:
                    status_str = "VERIFIED OK" if d["status"] == "ok" else "FAILED"
                    action_lines.append(f"  [{d['index']}] {d['action']}={d['value'][:30]} → {status_str}")

                    # ── Fix 2: Track per-field failures, skip after 2 ──
                    idx = d.get("index")
                    if idx is not None and d["status"] != "ok":
                        _field_fail_counts[idx] = _field_fail_counts.get(idx, 0) + 1
                        if _field_fail_counts[idx] >= 2 and idx not in _skipped_fields:
                            _skipped_fields.append(idx)
                            label = d.get("label", f"field_{idx}")
                            logger.warning("Field [%s] %s failed %d times — skipping permanently",
                                         idx, label, _field_fail_counts[idx])
                            action_lines.append(f"  [{idx}] → SKIPPED permanently (failed {_field_fail_counts[idx]}x)")

                exec_report = "\n".join(action_lines)
                step_summary += f"\nExecution results:\n{exec_report}"
                logger.info("Executed: %d ok, %d fail, %d skipped",
                           exec_result["filled"], exec_result["failed"], len(_skipped_fields))

            # ── Fix 2: Stuck loop detection — force action after 3 identical hashes ──
            if actions:
                action_hash = hashlib.md5(
                    json.dumps(actions, sort_keys=True).encode()
                ).hexdigest()[:8]
                _action_hashes.append(action_hash)
                recent = _action_hashes[-10:]
                for h in set(recent):
                    if recent.count(h) >= 3:
                        logger.warning(
                            "Dedup: hash %s repeated %dx — skipping involved fields and forcing submit",
                            h, recent.count(h),
                        )
                        # Skip all fields from the repeated action
                        for a in actions:
                            idx = a.get("index")
                            if idx is not None and idx not in _skipped_fields:
                                _skipped_fields.append(idx)
                        step_history.append(
                            f"SYSTEM: Loop detected (hash {h} repeated {recent.count(h)}x). "
                            f"Skipped fields {[a.get('index') for a in actions]}. "
                            f"Move to next unfilled fields or submit."
                        )
                        break

            step_history.append(step_summary)

            # Wait for page to settle after actions
            if intent in ("submit", "navigate", "dismiss", "explore"):
                await page.wait_for_timeout(3000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass
            else:
                await page.wait_for_timeout(1000)

            # -- PageFingerprint: detect stagnation after page settles --
            try:
                _fp_url = page.url
                _fp_elem_count = len(snapshot.get("fields", []))
                _fp_text_raw = await page.evaluate(
                    "document.body ? document.body.innerText.substring(0, 50000) : ''"
                )
                _fp_hash = __import__("hashlib").sha256(
                    _fp_text_raw.encode("utf-8", errors="ignore")
                ).hexdigest()[:16]
                _fp_current = (_fp_url, _fp_elem_count, _fp_hash)
                if _fp_current == _last_fingerprint:
                    _consecutive_stagnant += 1
                else:
                    _consecutive_stagnant = 0
                    _last_fingerprint = _fp_current
                if _consecutive_stagnant >= 2:
                    _stagnation_msg = (
                        f"WARNING: Page has not changed after your last {_consecutive_stagnant} actions. "
                        "Your click/fill may have had no effect. "
                        "Possible reasons: validation error blocking form advance, "
                        "button requires Enter key instead of click, overlay blocking interaction. "
                        "Try: use 'press' action with 'Enter', click a different element, "
                        "or check for error messages on the page."
                    )
                    step_history.append(_stagnation_msg)
                    logger.warning(
                        "PageFingerprint: stagnant for %d steps (url=%s hash=%s)",
                        _consecutive_stagnant, _fp_url[:60], _fp_hash,
                    )
            except Exception as _fp_err:
                logger.debug("PageFingerprint error (non-fatal): %s", _fp_err)

            # After submit, do one more loop — Claude will check if it worked
            if intent == "submit":
                await _save_debug_screenshot(page, f"step{step+1}_after_submit")
                continue

            continue

        # Unknown intent
        logger.warning("Unknown intent: %s", intent)
        step_history.append(step_summary)
        break

    if step >= MAX_STEPS - 1:
        logger.error("Claude orchestrator hit MAX_STEPS (%d)", MAX_STEPS)

    return {
        "steps_completed": min(step + 1, MAX_STEPS),
        "step_summaries": [{"details": all_details}] if all_details else [],
        "submitted": submitted,
        "total_filled": total_filled,
        "total_failed": total_failed,
        "skipped_fields": _skipped_fields,
    }
