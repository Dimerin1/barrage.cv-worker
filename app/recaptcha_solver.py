"""
Generic reCAPTCHA v2/v3 solver for external forms using 2Captcha.

Detects reCAPTCHA on page, extracts sitekey, solves via 2Captcha API,
and injects the token before form submission.
"""

import asyncio
import re
import logging
from typing import Optional

import httpx
from playwright.async_api import Page

from app.config import settings

logger = logging.getLogger("worker.recaptcha_solver")

API_CREATE_TASK = "https://api.2captcha.com/createTask"
API_GET_RESULT = "https://api.2captcha.com/getTaskResult"


async def detect_recaptcha(page: Page) -> Optional[dict]:
    """Detect reCAPTCHA on page. Returns {sitekey, version, action, enterprise} or None."""
    info = await page.evaluate("""() => {
        const result = {sitekey: null, version: null, action: null, enterprise: false};
        
        // Check for reCAPTCHA scripts
        const scripts = Array.from(document.querySelectorAll('script[src]'));
        const recaptchaScripts = scripts.filter(s => s.src.includes('recaptcha'));
        if (recaptchaScripts.length === 0) return null;
        
        result.enterprise = recaptchaScripts.some(s => s.src.includes('enterprise'));
        
        // Extract sitekey from render= parameter (v3)
        for (const s of recaptchaScripts) {
            const m = s.src.match(/render=([A-Za-z0-9_-]{40})/);
            if (m) {
                result.sitekey = m[1];
                result.version = 'v3';
                break;
            }
        }
        
        // Check for data-sitekey (v2)
        if (!result.sitekey) {
            const el = document.querySelector('[data-sitekey]');
            if (el) {
                result.sitekey = el.getAttribute('data-sitekey');
                result.version = el.getAttribute('data-size') === 'invisible' ? 'v2_invisible' : 'v2';
            }
        }
        
        // Extract sitekey from iframe k= parameter
        if (!result.sitekey) {
            const iframes = document.querySelectorAll('iframe[src*="recaptcha"]');
            for (const f of iframes) {
                const m = f.src.match(/[?&]k=([A-Za-z0-9_-]{40})/);
                if (m) {
                    result.sitekey = m[1];
                    result.version = result.version || 'v2';
                    break;
                }
            }
        }
        
        // Try to get action from wpcf7_recaptcha (WordPress CF7)
        if (typeof wpcf7_recaptcha !== 'undefined') {
            result.sitekey = result.sitekey || wpcf7_recaptcha.sitekey;
            if (wpcf7_recaptcha.actions) {
                result.action = wpcf7_recaptcha.actions.contactform || 
                               wpcf7_recaptcha.actions.homepage || 
                               Object.values(wpcf7_recaptcha.actions)[0];
            }
        }
        
        // Check for CF7 recaptcha module (loads via inline script with wpcf7_recaptcha var)
        if (!result.action) {
            const scripts = Array.from(document.querySelectorAll('script:not([src])'));
            for (const s of scripts) {
                const txt = s.textContent || '';
                if (txt.includes('wpcf7_recaptcha')) {
                    // CF7 always uses 'contactform' action for form submissions
                    result.action = 'contactform';
                    // Try to extract sitekey from inline config
                    const m = txt.match(/sitekey['":\s]+['"]([A-Za-z0-9_-]{40})['"]/);
                    if (m && !result.sitekey) result.sitekey = m[1];
                    break;
                }
            }
        }
        
        // Check for CF7 recaptcha script (loaded externally)
        if (!result.action) {
            const cf7Scripts = Array.from(document.querySelectorAll('script[src*="contact-form-7"][src*="recaptcha"]'));
            if (cf7Scripts.length > 0) result.action = 'contactform';
        }
        
        // Default action for v3
        if (result.version === 'v3' && !result.action) {
            result.action = 'submit';
        }
        
        return result.sitekey ? result : null;
    }""")
    
    if info:
        logger.info("Detected reCAPTCHA: version=%s, enterprise=%s, sitekey=%s..., action=%s",
                     info.get("version"), info.get("enterprise"), 
                     (info.get("sitekey") or "")[:20], info.get("action"))
    return info


async def solve_recaptcha(page: Page) -> bool:
    """Detect and solve reCAPTCHA on page. Returns True if solved, False if not needed or failed."""
    api_key = settings.twocaptcha_api_key
    if not api_key:
        logger.warning("No 2Captcha API key configured — skipping CAPTCHA solving")
        return False
    
    info = await detect_recaptcha(page)
    if not info:
        logger.debug("No reCAPTCHA detected on page")
        return False
    
    sitekey = info["sitekey"]
    version = info.get("version", "v2")
    action = info.get("action", "submit")
    enterprise = info.get("enterprise", False)
    page_url = page.url
    
    # Determine 2Captcha task type
    if version == "v3":
        task_type = "RecaptchaV3TaskProxyless"
    elif enterprise:
        task_type = "RecaptchaV2EnterpriseTaskProxyless"
    else:
        task_type = "RecaptchaV2TaskProxyless"
    
    logger.info("Solving %s (type=%s, action=%s) via 2Captcha...", version, task_type, action)
    
    # Build task
    task = {
        "type": task_type,
        "websiteURL": page_url,
        "websiteKey": sitekey,
    }
    if version == "v3":
        task["minScore"] = 0.7
        task["pageAction"] = action
    if version in ("v2", "v2_invisible"):
        task["isInvisible"] = version == "v2_invisible"
    
    # Submit to 2Captcha
    async with httpx.AsyncClient(timeout=30) as client:
        try:
            resp = await client.post(API_CREATE_TASK, json={
                "clientKey": api_key,
                "task": task,
            })
            result = resp.json()
        except Exception as e:
            logger.error("2Captcha createTask failed: %s", e)
            return False
    
    if result.get("errorId", 1) != 0:
        logger.error("2Captcha createTask error: %s", result)
        return False
    
    task_id = result.get("taskId")
    if not task_id:
        logger.error("No taskId in response: %s", result)
        return False
    
    logger.info("2Captcha task %s submitted — polling for solution...", task_id)
    
    # Poll for result (up to 120s)
    token = None
    async with httpx.AsyncClient(timeout=30) as client:
        for attempt in range(24):
            await asyncio.sleep(5)
            try:
                resp = await client.post(API_GET_RESULT, json={
                    "clientKey": api_key,
                    "taskId": task_id,
                })
                result = resp.json()
            except Exception as e:
                logger.warning("Poll %d error: %s", attempt + 1, e)
                continue
            
            status = result.get("status")
            if status == "ready":
                solution = result.get("solution", {})
                token = solution.get("gRecaptchaResponse") or solution.get("token")
                if token:
                    logger.info("2Captcha solved! Token: %s...", token[:40])
                break
            elif status == "processing":
                continue
            else:
                logger.error("2Captcha error: %s", result.get("errorCode", "unknown"))
                return False
    
    if not token:
        logger.error("2Captcha timeout — no solution after 120s")
        return False
    
    # Inject token into page AND override grecaptcha.execute so CF7/etc can't replace it
    injected = await page.evaluate("""(token) => {
        let injected = false;
        
        // 1. Set g-recaptcha-response textarea (standard reCAPTCHA)
        document.querySelectorAll('textarea[name="g-recaptcha-response"]').forEach(el => {
            el.value = token;
            el.textContent = token;
            injected = true;
        });
        
        // 2. Set hidden input (CF7 style)
        const cf7Input = document.querySelector('input[name="_wpcf7_recaptcha_response"]');
        if (cf7Input) {
            cf7Input.value = token;
            injected = true;
        }
        
        // 3. Set any generic recaptcha response inputs
        document.querySelectorAll('input[name*="recaptcha"], input[name*="captcha_response"]').forEach(el => {
            el.value = token;
            injected = true;
        });
        
        // 4. CRITICAL: Override grecaptcha.execute to return our token
        // CF7 and other frameworks call grecaptcha.execute() during form submit,
        // which generates a new (low-score) token that overwrites ours.
        // By overriding execute(), we ensure our 2Captcha token is always used.
        if (typeof grecaptcha !== 'undefined') {
            const _origExecute = grecaptcha.execute;
            grecaptcha.execute = function() {
                return Promise.resolve(token);
            };
            // Also override enterprise version if present
            if (grecaptcha.enterprise) {
                grecaptcha.enterprise.execute = function() {
                    return Promise.resolve(token);
                };
            }
            injected = true;
        }
        
        // 5. Also intercept the wpcf7grecaptchaexecuted event that CF7 listens for
        // CF7 dispatches this event after getting a token — fire it with our token
        try {
            const evt = new CustomEvent('wpcf7grecaptchaexecuted', {
                detail: { action: 'contactform', token: token }
            });
            document.dispatchEvent(evt);
        } catch(e) {}
        
        return injected;
    }""", token)
    
    if injected:
        logger.info("reCAPTCHA token injected + grecaptcha.execute overridden")
    else:
        logger.warning("Could not find injection point for reCAPTCHA token — trying to proceed anyway")
    
    return True
