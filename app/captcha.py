"""
2Captcha reCAPTCHA solver for LinkedIn security challenges.

LinkedIn's current (2026-03) checkpoint flow:
- Shows the login form again at /checkpoint/lg/login-submit
- reCAPTCHA Enterprise runs INVISIBLY on form submission
- No captchaInternal iframe, no captchaUserResponseToken field
- Token must be injected via grecaptcha.enterprise.execute() override
- Then the login form (.login__form) is re-submitted
"""

import asyncio
import re
import logging
from typing import Optional

import httpx
from playwright.async_api import Page, Frame

from app.config import settings

logger = logging.getLogger("worker.captcha")

API_CREATE_TASK = "https://api.2captcha.com/createTask"
API_GET_RESULT = "https://api.2captcha.com/getTaskResult"


async def dump_diagnostics(page: Page) -> None:
    """Save page HTML + iframe info for debugging."""
    try:
        import os
        from app.config import screenshots_dir
        sdir = screenshots_dir()

        html = await page.content()
        with open(os.path.join(sdir, "challenge_page.html"), "w") as f:
            f.write(html)
        logger.info("Saved challenge page HTML (%d bytes)" % len(html))

        # Log all frames
        frames = page.frames
        for i, frame in enumerate(frames):
            logger.info("Frame %d: name=%s url=%s" % (i, frame.name, frame.url))

        # Try to dump the captchaInternal iframe content
        for frame in frames:
            if "captchaInternal" in frame.url:
                try:
                    iframe_html = await frame.content()
                    with open(os.path.join(sdir, "captcha_internal_iframe.html"), "w") as f:
                        f.write(iframe_html)
                    logger.info("Saved captchaInternal iframe HTML (%d bytes)" % len(iframe_html))
                except Exception as e:
                    logger.debug("Could not dump iframe HTML: %s" % str(e))
    except Exception as e:
        logger.debug("Diagnostics error: %s" % str(e))


async def find_captcha_internal_frame(page: Page) -> Optional[Frame]:
    """Find the captchaInternal iframe frame in the page."""
    for frame in page.frames:
        if "captchaInternal" in frame.url:
            logger.info("Found captchaInternal frame: %s" % frame.url)
            return frame
    logger.warning("captchaInternal iframe not found")
    return None


async def extract_sitekey_from_frame(frame: Frame) -> Optional[str]:
    """Extract reCAPTCHA sitekey from within a frame context."""

    # Method 1: data-sitekey attribute
    sitekey = await frame.evaluate("""
        () => {
            const el = document.querySelector('[data-sitekey]');
            return el ? el.getAttribute('data-sitekey') : null;
        }
    """)
    if sitekey:
        logger.info("Found sitekey via data-sitekey in iframe: %s..." % sitekey[:20])
        return sitekey

    # Method 2: reCAPTCHA iframe k= parameter (iframe within the iframe)
    sitekey = await frame.evaluate("""
        () => {
            const iframes = document.querySelectorAll('iframe');
            for (const iframe of iframes) {
                const src = iframe.src || '';
                if (src.includes('recaptcha') && src.includes('k=')) {
                    const m = src.match(/[?&]k=([^&]+)/);
                    if (m) return m[1];
                }
            }
            return null;
        }
    """)
    if sitekey:
        logger.info("Found sitekey via iframe k= in captchaInternal: %s..." % sitekey[:20])
        return sitekey

    # Method 3: Regex on frame content
    content = await frame.content()
    m = re.search(r'data-sitekey=["\']([^"\']+)', content)
    if m:
        sitekey = m.group(1)
        logger.info("Found sitekey via regex in frame: %s..." % sitekey[:20])
        return sitekey

    # Method 4: Script render parameter
    m = re.search(r'render=([A-Za-z0-9_-]{40})', content)
    if m:
        sitekey = m.group(1)
        logger.info("Found sitekey via render param in frame: %s..." % sitekey[:20])
        return sitekey

    # Method 5: Hidden input
    sitekey = await frame.evaluate("""
        () => {
            const el = document.querySelector('input[name="captchaSiteKey"]');
            return el ? el.value : null;
        }
    """)
    if sitekey:
        logger.info("Found sitekey via hidden input in frame: %s..." % sitekey[:20])
        return sitekey

    return None


async def extract_sitekey_from_page(page: Page) -> Optional[str]:
    """Fallback: Extract sitekey from the main page."""
    # Check enterprise.js render parameter
    content = await page.content()
    m = re.search(r'enterprise\.js\?render=([A-Za-z0-9_-]+)', content)
    if m:
        sitekey = m.group(1)
        logger.info("Found sitekey via enterprise.js render: %s..." % sitekey[:20])
        return sitekey

    # Check reCAPTCHA anchor iframe k= parameter
    sitekey = await page.evaluate("""
        () => {
            const iframes = document.querySelectorAll('iframe');
            for (const iframe of iframes) {
                const src = iframe.src || '';
                if (src.includes('recaptcha') && src.includes('k=')) {
                    const m = src.match(/[?&]k=([^&]+)/);
                    if (m) return m[1];
                }
            }
            return null;
        }
    """)
    if sitekey:
        logger.info("Found sitekey via page iframe k=: %s..." % sitekey[:20])
        return sitekey

    return None


async def detect_recaptcha_type(page: Page, frame: Optional[Frame] = None) -> str:
    """Detect Enterprise vs regular reCAPTCHA. Check both page and iframe."""
    target = frame or page

    type_info = await target.evaluate("""
        () => {
            var info = { enterprise_markers: [], type: 'unknown' };
            document.querySelectorAll('script[src]').forEach(s => {
                if (s.src.includes('enterprise')) {
                    info.enterprise_markers.push('enterprise.js');
                }
            });
            document.querySelectorAll('iframe').forEach(f => {
                if (f.src && f.src.includes('recaptcha/enterprise')) {
                    info.enterprise_markers.push('enterprise iframe');
                }
            });
            if (typeof grecaptcha !== 'undefined' && grecaptcha.enterprise) {
                info.enterprise_markers.push('grecaptcha.enterprise');
            }
            info.type = info.enterprise_markers.length > 0 ? 'enterprise' : 'regular';
            return info;
        }
    """)
    logger.info("reCAPTCHA type in %s: %s" % (
        "iframe" if frame else "page", str(type_info)))
    return type_info.get("type", "regular")


async def submit_to_2captcha(api_key: str, sitekey: str, page_url: str,
                              task_type: str, is_invisible: bool = False) -> Optional[str]:
    """Submit task to 2Captcha and poll for token."""
    logger.info("Submitting %s to 2Captcha (url=%s, key=%s..., invisible=%s)" % (
        task_type, page_url, sitekey[:20], is_invisible))

    task_payload = {
        "type": task_type,
        "websiteURL": page_url,
        "websiteKey": sitekey,
    }
    if is_invisible:
        task_payload["isInvisible"] = True

    async with httpx.AsyncClient(timeout=30) as client:
        try:
            resp = await client.post(API_CREATE_TASK, json={
                "clientKey": api_key,
                "task": task_payload,
            })
            result = resp.json()
            logger.info("createTask: %s" % str(result))
        except Exception as e:
            logger.error("createTask failed: %s" % str(e))
            return None

    if result.get("errorId", 1) != 0:
        logger.error("createTask error: %s" % str(result))
        return None

    task_id = result.get("taskId")
    if not task_id:
        logger.error("No taskId: %s" % str(result))
        return None

    logger.info("Task %s — polling..." % task_id)

    async with httpx.AsyncClient(timeout=30) as client:
        for attempt in range(30):
            await asyncio.sleep(5)
            try:
                resp = await client.post(API_GET_RESULT, json={
                    "clientKey": api_key,
                    "taskId": task_id,
                })
                result = resp.json()
            except Exception as e:
                logger.warning("Poll %d error: %s" % (attempt + 1, str(e)))
                continue

            status = result.get("status")
            if status == "ready":
                solution = result.get("solution", {})
                token = solution.get("gRecaptchaResponse") or solution.get("token")
                if token:
                    logger.info("Solved! Token: %s..." % token[:40])
                    return token
                logger.error("Ready but no token: %s" % str(result))
                return None
            elif status == "processing":
                continue
            else:
                error_code = result.get("errorCode", "unknown")
                logger.error("2Captcha error: %s" % error_code)
                return None

    logger.error("2Captcha timeout")
    return None


async def inject_token_into_frame(frame: Frame, token: str) -> dict:
    """Inject token into the captchaInternal iframe's reCAPTCHA response."""
    result = await frame.evaluate("""
        (token) => {
            var info = {
                textarea_found: false,
                textarea_set: false,
                callbacks_triggered: [],
                enterprise_execute: false
            };

            // Set ALL g-recaptcha-response textareas
            var textareas = document.querySelectorAll('textarea[name="g-recaptcha-response"]');
            textareas.forEach(ta => {
                ta.value = token;
                ta.style.display = 'block';
                info.textarea_set = true;
            });

            var ta = document.getElementById('g-recaptcha-response');
            if (ta) {
                ta.value = token;
                info.textarea_found = true;
                info.textarea_set = true;
            }

            // Try all g-recaptcha-response-* textareas (reCAPTCHA creates numbered ones)
            document.querySelectorAll('textarea[id^="g-recaptcha-response"]').forEach(ta => {
                ta.value = token;
                info.textarea_found = true;
                info.textarea_set = true;
            });

            // Trigger callbacks via ___grecaptcha_cfg
            if (typeof ___grecaptcha_cfg !== 'undefined' && ___grecaptcha_cfg.clients) {
                try {
                    Object.keys(___grecaptcha_cfg.clients).forEach(k => {
                        var client = ___grecaptcha_cfg.clients[k];
                        (function walk(obj, path) {
                            if (!obj || typeof obj !== 'object') return;
                            Object.keys(obj).forEach(key => {
                                var val = obj[key];
                                if (typeof val === 'function' && key !== 'bind') {
                                    try {
                                        val(token);
                                        info.callbacks_triggered.push(path + '.' + key);
                                    } catch(e) {}
                                } else if (typeof val === 'object' && val !== null &&
                                           key !== 'window' && key !== 'document') {
                                    walk(val, path + '.' + key);
                                }
                            });
                        })(client, 'client[' + k + ']');
                    });
                } catch(e) {
                    info.callbacks_triggered.push('walk_error: ' + e.message);
                }
            }

            // data-callback attribute
            var el = document.querySelector('[data-callback]');
            if (el) {
                var cbName = el.getAttribute('data-callback');
                if (cbName && typeof window[cbName] === 'function') {
                    try { window[cbName](token); info.callbacks_triggered.push(cbName); }
                    catch(e) {}
                }
            }

            // Try to auto-submit if there's a form
            var form = document.querySelector('form');
            if (form) {
                info.has_form = true;
            }

            return info;
        }
    """, token)
    return result


async def inject_token_enterprise(page: Page, token: str) -> dict:
    """
    Inject token for LinkedIn's invisible reCAPTCHA Enterprise.
    
    LinkedIn's current checkpoint page has NO captchaInternal iframe and
    NO captchaUserResponseToken field. Instead, reCAPTCHA Enterprise runs
    invisibly via enterprise.js?render=SITEKEY. The token is obtained via
    grecaptcha.enterprise.execute() which LinkedIn calls on form submit.
    
    We override grecaptcha.enterprise.execute() to return our 2Captcha token,
    then re-submit the login form so LinkedIn's JS picks up our token.
    """
    result = await page.evaluate("""
        (token) => {
            var info = {
                enterprise_override: false,
                textarea_set: false,
                callbacks_triggered: [],
                login_form_found: false
            };

            // 1. Override grecaptcha.enterprise.execute to return our token
            if (typeof grecaptcha !== 'undefined' && grecaptcha.enterprise) {
                var origExecute = grecaptcha.enterprise.execute;
                grecaptcha.enterprise.execute = function() {
                    return Promise.resolve(token);
                };
                // Also override getResponse
                grecaptcha.enterprise.getResponse = function() {
                    return token;
                };
                info.enterprise_override = true;
            }

            // 2. Also override regular grecaptcha if present
            if (typeof grecaptcha !== 'undefined' && grecaptcha.execute) {
                grecaptcha.execute = function() {
                    return Promise.resolve(token);
                };
                grecaptcha.getResponse = function() {
                    return token;
                };
            }

            // 3. Set any g-recaptcha-response textareas (belt and suspenders)
            document.querySelectorAll('textarea[id^="g-recaptcha-response"]').forEach(ta => {
                ta.value = token;
                info.textarea_set = true;
            });
            document.querySelectorAll('textarea[name="g-recaptcha-response"]').forEach(ta => {
                ta.value = token;
                info.textarea_set = true;
            });

            // 4. Set captchaUserResponseToken if it exists (legacy path)
            var tokenField = document.querySelector('input[name="captchaUserResponseToken"]');
            if (tokenField) {
                tokenField.value = token;
                info.token_field_set = true;
            }

            // 5. Try triggering ___grecaptcha_cfg callbacks
            if (typeof ___grecaptcha_cfg !== 'undefined' && ___grecaptcha_cfg.clients) {
                try {
                    Object.keys(___grecaptcha_cfg.clients).forEach(k => {
                        var client = ___grecaptcha_cfg.clients[k];
                        (function walk(obj, path) {
                            if (!obj || typeof obj !== 'object') return;
                            Object.keys(obj).forEach(key => {
                                var val = obj[key];
                                if (typeof val === 'function' && key !== 'bind') {
                                    try {
                                        val(token);
                                        info.callbacks_triggered.push(path + '.' + key);
                                    } catch(e) {}
                                } else if (typeof val === 'object' && val !== null &&
                                           key !== 'window' && key !== 'document') {
                                    walk(val, path + '.' + key);
                                }
                            });
                        })(client, 'client[' + k + ']');
                    });
                } catch(e) {
                    info.callbacks_triggered.push('walk_error: ' + e.message);
                }
            }

            // 6. Check for login form
            var loginForm = document.querySelector('form.login__form');
            if (loginForm) info.login_form_found = true;

            return info;
        }
    """, token)
    return result


async def inject_token_into_parent(page: Page, token: str) -> dict:
    """Legacy: Set captchaUserResponseToken on the parent page."""
    result = await page.evaluate("""
        (token) => {
            var info = { token_field_set: false, g_textarea_set: false };

            // Set LinkedIn's captchaUserResponseToken
            var field = document.querySelector('input[name="captchaUserResponseToken"]');
            if (field) {
                field.value = token;
                info.token_field_set = true;
            }

            // Also set any g-recaptcha-response textareas on parent
            document.querySelectorAll('textarea[id^="g-recaptcha-response"]').forEach(ta => {
                ta.value = token;
                info.g_textarea_set = true;
            });

            return info;
        }
    """, token)
    return result


async def solve_recaptcha(page: Page) -> bool:
    """
    Solve LinkedIn's reCAPTCHA security challenge.

    Two paths:
    A) Legacy: captchaInternal iframe with visible CAPTCHA
       → extract sitekey from iframe, solve, inject into iframe, submit captcha-challenge form
    B) Current (2026-03): Invisible reCAPTCHA Enterprise on login form
       → extract sitekey from enterprise.js, solve as Enterprise, override
         grecaptcha.enterprise.execute(), click the login submit button
    """
    api_key = settings.twocaptcha_api_key
    if not api_key:
        logger.error("No 2Captcha API key")
        return False

    logger.info("Starting LinkedIn CAPTCHA solve on %s" % page.url)

    # Dump diagnostics
    await dump_diagnostics(page)

    # Step 1: Find captchaInternal iframe (may not exist on new pages)
    captcha_frame = await find_captcha_internal_frame(page)

    # Step 2: Extract sitekey — try iframe first, then parent page
    sitekey = None
    solve_url = page.url  # default to parent URL

    if captcha_frame:
        sitekey = await extract_sitekey_from_frame(captcha_frame)
        if sitekey:
            solve_url = captcha_frame.url
            logger.info("Using iframe URL for solve: %s" % solve_url)

    if not sitekey:
        logger.info("No sitekey in iframe, trying parent page...")
        sitekey = await extract_sitekey_from_page(page)
        solve_url = page.url

    if not sitekey:
        logger.error("Could not find sitekey anywhere")
        return False

    # Step 3: Detect type and determine task types to try
    recaptcha_type = await detect_recaptcha_type(page, captcha_frame)
    is_enterprise = recaptcha_type == "enterprise"

    # Enterprise first when detected — V2 tokens get rejected by Enterprise backend
    if is_enterprise:
        task_types = [
            "RecaptchaV2EnterpriseTaskProxyless",
            "RecaptchaV2TaskProxyless",
        ]
    else:
        task_types = [
            "RecaptchaV2TaskProxyless",
            "RecaptchaV2EnterpriseTaskProxyless",
        ]
    logger.info("Will try task types: %s (sitekey=%s..., url=%s, enterprise=%s)" % (
        " -> ".join(task_types), sitekey[:20], solve_url, is_enterprise))

    # Step 4: Submit to 2Captcha — Enterprise uses invisible mode
    token = None
    for task_type in task_types:
        is_invisible = "Enterprise" in task_type and is_enterprise
        token = await submit_to_2captcha(api_key, sitekey, solve_url, task_type,
                                          is_invisible=is_invisible)
        if token:
            logger.info("Got token with %s" % task_type)
            break
        logger.warning("%s failed, trying next..." % task_type)

    if not token:
        logger.error("All task types failed")
        return False

    # Step 5: Inject token — use enterprise path if no iframe
    if captcha_frame:
        # Legacy path: inject into iframe
        iframe_result = await inject_token_into_frame(captcha_frame, token)
        logger.info("Iframe injection: %s" % str(iframe_result))

    # Enterprise path: override grecaptcha.enterprise.execute()
    try:
        enterprise_result = await inject_token_enterprise(page, token)
        logger.info("Enterprise injection: %s" % str(enterprise_result))
    except Exception as e:
        # Navigation during injection = CAPTCHA accepted
        logger.info("Enterprise injection caused navigation (CAPTCHA accepted!): %s" % str(e))
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:
            pass
        logger.info("Post-navigation URL: %s" % page.url)
        return True

    # Also do legacy parent injection (belt and suspenders)
    if not captcha_frame:
        try:
            parent_result = await inject_token_into_parent(page, token)
            logger.info("Parent injection: %s" % str(parent_result))
        except Exception as e:
            logger.info("Parent injection caused navigation: %s" % str(e))
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:
                pass
            return True

    # Step 6: Wait for callbacks to propagate
    await asyncio.sleep(2)

    # Check if callbacks already triggered navigation
    current_url = page.url
    if "feed" in current_url:
        logger.info("Redirected to feed!")
        return True
    if "checkpoint" not in current_url and "challenge" not in current_url:
        logger.info("Left challenge page: %s" % current_url)
        return True

    # Step 7: Submit the form
    # New path: click the login submit button (triggers enterprise.execute() which
    # returns our token). Old path: submit captcha-challenge form.
    logger.info("Submitting form (enterprise=%s)..." % is_enterprise)
    try:
        submitted = await page.evaluate("""
            (isEnterprise) => {
                // New LinkedIn: click the login submit button to trigger
                // reCAPTCHA Enterprise flow with our overridden execute()
                if (isEnterprise) {
                    var loginBtn = document.querySelector('button[data-litms-control-urn="login-submit"]');
                    if (loginBtn) {
                        loginBtn.click();
                        return 'login-submit-btn';
                    }
                    var loginForm = document.querySelector('form.login__form');
                    if (loginForm) {
                        loginForm.submit();
                        return 'login-form';
                    }
                }
                // Legacy: captcha-challenge form
                var form = document.getElementById('captcha-challenge');
                if (form) {
                    form.classList.remove('hidden__imp');
                    form.submit();
                    return 'captcha-challenge';
                }
                // Last resort: first visible form
                var forms = document.querySelectorAll('form:not(.hidden__imp)');
                for (var i = 0; i < forms.length; i++) {
                    if (forms[i].action && forms[i].action.includes('login-submit')) {
                        forms[i].submit();
                        return 'login-submit-form';
                    }
                }
                if (forms.length > 0) {
                    forms[0].submit();
                    return 'first-form';
                }
                return 'no-form';
            }
        """, is_enterprise)
        logger.info("Form submit method: %s" % submitted)
    except Exception as e:
        logger.info("Form submit triggered navigation: %s" % str(e))
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:
            pass
        return True

    # Step 8: Wait for navigation
    logger.info("Waiting for navigation...")
    try:
        await page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass

    await asyncio.sleep(3)
    final_url = page.url
    logger.info("URL after submit: %s" % final_url)

    # Take post-solve screenshot
    try:
        import os as _os
        from app.config import screenshots_dir as _sd
        await page.screenshot(path=_os.path.join(_sd(), "post_captcha_solve.png"))
    except Exception:
        pass

    # Verify we actually left the challenge page
    if "feed" in final_url:
        logger.info("CAPTCHA solved — on feed!")
        return True
    if "checkpoint" in final_url or "challenge" in final_url:
        logger.error("Still on challenge page after solve — CAPTCHA token likely rejected")
        return False

    # Ended up somewhere else (login page, verification, etc.) — consider it progress
    logger.info("Left challenge page — CAPTCHA likely accepted (now at: %s)" % final_url)
    return True
