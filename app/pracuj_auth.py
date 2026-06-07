"""
Pracuj.pl authentication — login check + credential login.

Mirrors linkedin_auth.py patterns:
- Check if already logged in via page element detection
- Login using encrypted credentials from DB
- Wait for successful redirect / profile indicator
- Report auth failures back to the system

Pracuj.pl uses standard email+password login at login.pracuj.pl.
No CAPTCHA observed, no multi-step verification — simpler than LinkedIn.
"""

import asyncio
import re
import logging
import shutil
import os
from typing import Optional

from app.browser import BrowserEngine
from app.crypto import decrypt_credential
from app import db
from app.config import settings

logger = logging.getLogger("worker.pracuj_auth")

# ─── Pracuj.pl URLs ──────────────────────────────────
PRACUJ_LOGIN_URL = "https://login.pracuj.pl/"
PRACUJ_BASE_URL = "https://www.pracuj.pl"
PRACUJ_PROFILE_URL = "https://www.pracuj.pl/profil"
PRACUJ_SESSION_DIR = settings.pracuj_session_dir


class PracujAuthError(Exception):
    """Raised when Pracuj.pl login fails."""
    pass


# ─── Cloudflare Turnstile handling ────────────────────

async def handle_cloudflare_challenge(browser: BrowserEngine, timeout: int = 30000) -> bool:
    """
    Detect and solve Cloudflare Turnstile challenge using 2Captcha.
    Same pattern as LinkedIn's solve_recaptcha but for Turnstile.
    Returns True if solved or no challenge present.
    """
    page = browser.page

    # Check if we're on a Cloudflare challenge page
    try:
        page_text = await page.text_content("body") or ""
        cf_keywords = ["Performing security verification", "Verify you are human", "Just a moment", "Przeprowadzanie weryfikacji zabezpiecze"]
        is_cf = any(kw in page_text for kw in cf_keywords)
        if not is_cf:
            return True  # No challenge
    except Exception:
        return True

    logger.info("Cloudflare Turnstile challenge detected — solving via 2Captcha")
    await browser.take_screenshot("cloudflare_challenge_detected")

    # Extract the Turnstile sitekey — check iframe URLs first (most reliable)
    sitekey = None
    try:
        for frame in page.frames:
            if "challenges.cloudflare.com" in frame.url and "turnstile" in frame.url:
                m = re.search(r'/(0x[A-Za-z0-9_-]{20,})', frame.url)
                if m:
                    sitekey = m.group(1)
                    logger.info(f"Found sitekey from CF iframe URL: {sitekey}")
                    break
    except Exception as e:
        logger.warning(f"Could not extract sitekey from iframes: {e}")

    # Fallback: try page DOM
    if not sitekey:
        try:
            sitekey = await page.evaluate("""() => {
                var el = document.querySelector('[data-sitekey]');
                if (el) return el.getAttribute('data-sitekey');
                var cf = document.querySelector('.cf-turnstile');
                if (cf) return cf.getAttribute('data-sitekey');
                var iframes = document.querySelectorAll('iframe');
                for (var i = 0; i < iframes.length; i++) {
                    var src = iframes[i].src || '';
                    if (src.includes('challenges.cloudflare.com')) {
                        var m = src.match(/[?&]k=([^&]+)/);
                        if (m) return m[1];
                    }
                }
                return null;
            }""")
        except Exception as e:
            logger.warning(f"Could not extract Turnstile sitekey from DOM: {e}")

    if not sitekey:
        # Try from page HTML via regex
        try:
            html = await page.content()
            m = re.search(r'data-sitekey=["\'](0x[A-Za-z0-9_-]+)', html)
            if m:
                sitekey = m.group(1)
        except Exception:
            pass

    if not sitekey:
        logger.error("Could not find Turnstile sitekey — cannot solve")
        await browser.take_screenshot("cloudflare_no_sitekey")
        return False

    logger.info(f"Turnstile sitekey: {sitekey[:30]}...")

    # Extract turnstile render params (needed for managed Cloudflare challenges)
    # Inject interceptor, reload page, capture cData/chlPageData/action
    turnstile_params = {}
    try:
        await page.evaluate("""() => {
            window.__cfTurnstileParams = {};
            const origRender = window.turnstile ? window.turnstile.render : null;
            const hook = () => {
                if (window.turnstile && window.turnstile.render && window.turnstile.render !== intercepted) {
                    window.turnstile.render = intercepted;
                }
            };
            function intercepted(container, params) {
                window.__cfTurnstileParams = {
                    sitekey: params.sitekey || '',
                    action: params.action || '',
                    cData: params.cData || '',
                    chlPageData: params.chlPageData || ''
                };
                window.__cfTurnstileCallback = params.callback;
                return 'intercepted';
            }
            // Poll until turnstile appears
            const iv = setInterval(() => {
                if (window.turnstile) {
                    clearInterval(iv);
                    window.turnstile.render = intercepted;
                }
            }, 50);
        }""")
        # Reload to trigger the render with our interceptor
        await page.reload(wait_until="domcontentloaded", timeout=15000)
        await asyncio.sleep(3)

        turnstile_params = await page.evaluate("() => window.__cfTurnstileParams || {}")
        logger.info(f"Turnstile render params: action={turnstile_params.get('action')}, cData={str(turnstile_params.get('cData',''))[:30]}, chlPageData={str(turnstile_params.get('chlPageData',''))[:30]}")
    except Exception as e:
        logger.warning(f"Could not intercept turnstile.render: {e}")

    # Submit to 2Captcha Turnstile solver
    api_key = settings.twocaptcha_api_key
    if not api_key:
        logger.error("No 2Captcha API key configured")
        return False

    page_url = page.url

    import httpx
    API_CREATE_TASK = "https://api.2captcha.com/createTask"
    API_GET_RESULT = "https://api.2captcha.com/getTaskResult"

    # Build task with extracted params
    task_payload = {
        "type": "TurnstileTaskProxyless",
        "websiteURL": page_url,
        "websiteKey": sitekey,
    }
    if turnstile_params.get("action"):
        task_payload["action"] = turnstile_params["action"]
    if turnstile_params.get("cData"):
        task_payload["data"] = turnstile_params["cData"]
    if turnstile_params.get("chlPageData"):
        task_payload["pagedata"] = turnstile_params["chlPageData"]

    # Create task
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(API_CREATE_TASK, json={
                "clientKey": api_key,
                "task": task_payload
            })
            result = resp.json()
            logger.info(f"2Captcha createTask: {result}")
    except Exception as e:
        logger.error(f"2Captcha createTask failed: {e}")
        return False

    if result.get("errorId", 1) != 0:
        logger.error(f"2Captcha error: {result}")
        return False

    task_id = result.get("taskId")
    if not task_id:
        logger.error(f"No taskId: {result}")
        return False

    # Poll for result
    token = None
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
                logger.warning(f"Poll {attempt + 1} error: {e}")
                continue

            status = result.get("status")
            if status == "ready":
                token = result.get("solution", {}).get("token")
                if token:
                    logger.info(f"Turnstile solved! Token: {token[:40]}...")
                break
            elif status == "processing":
                continue
            else:
                logger.error(f"2Captcha error: {result.get('errorCode', 'unknown')}")
                return False

    if not token:
        logger.error("2Captcha Turnstile solve timeout")
        return False

    # Inject token into the page
    try:
        await page.evaluate("""
            (token) => {
                // Find turnstile response input and set it
                const inputs = document.querySelectorAll('input[name="cf-turnstile-response"], [name="cf-turnstile-response"]');
                inputs.forEach(el => { el.value = token; });

                // Try callback
                if (window.turnstileCallback) window.turnstileCallback(token);
                if (window.__cfTurnstileCallback) window.__cfTurnstileCallback(token);

                // Try turnstile API
                if (window.turnstile) {
                    const widgets = document.querySelectorAll('.cf-turnstile');
                    widgets.forEach(w => {
                        const id = w.getAttribute('data-widget-id');
                        if (id) turnstile.getResponse(id);
                    });
                }
            }
        """, token)
        logger.info("Injected Turnstile token")
    except Exception as e:
        logger.warning(f"Token injection error: {e}")

    # Wait for page to navigate away from challenge
    elapsed = 0
    while elapsed < (timeout / 1000):
        await asyncio.sleep(2)
        elapsed += 2
        try:
            page_text = await page.text_content("body") or ""
            if not any(kw in page_text for kw in cf_keywords):
                logger.info(f"Cloudflare challenge resolved after {elapsed}s")
                await asyncio.sleep(1)
                return True
        except Exception:
            # Page might be navigating
            await asyncio.sleep(1)
            return True

    logger.warning(f"Cloudflare challenge did not resolve within {timeout // 1000}s")
    await browser.take_screenshot("cloudflare_stuck")
    return False

async def is_logged_in(browser: BrowserEngine) -> bool:
    """
    Check if user is currently logged into Pracuj.pl.

    Navigates to pracuj.pl and looks for profile indicators
    (logged-in users see their account menu in the header).
    """
    page = browser.page

    try:
        await page.goto(PRACUJ_BASE_URL, wait_until="domcontentloaded", timeout=15000)
        await asyncio.sleep(1)
    except Exception as e:
        logger.warning(f"Could not navigate to Pracuj.pl for session check: {e}")
        return False

    # Handle Cloudflare challenge if present
    if not await handle_cloudflare_challenge(browser):
        logger.warning("Cloudflare challenge blocked session check")
        return False

    # --- POSITIVE check: look for logged-in indicators ---
    # Logged-in users see a user menu / profile avatar in the header
    try:
        profile_indicator = page.locator(
            '[data-test="header-user-menu"], '
            '[data-test="user-menu"], '
            'button[data-test="menu-profile"], '
            'a[href*="/profil"], '
            'a[href*="/konto"]'
        )
        if await profile_indicator.count() > 0:
            logger.info("Already logged into Pracuj.pl (profile indicator found)")
            return True
    except Exception:
        pass

    # --- NEGATIVE check: look for login button ---
    try:
        login_button = page.locator(
            'a[href*="login.pracuj.pl"], '
            'button:has-text("Zaloguj"), '
            'a:has-text("Zaloguj sie")'
        )
        if await login_button.count() > 0:
            logger.info("Not logged into Pracuj.pl (login button visible)")
            return False
    except Exception:
        pass

    # Ambiguous — assume not logged in
    logger.info("Pracuj.pl login state ambiguous — assuming not logged in")
    return False


async def login(browser: BrowserEngine, user_id: str) -> bool:
    """
    Login to Pracuj.pl using encrypted credentials from the database.

    Returns True if login successful, raises PracujAuthError on failure.
    """
    page = browser.page

    # Get encrypted credentials from DB
    creds = await db.get_pracuj_credentials(user_id)
    if not creds:
        raise PracujAuthError("No Pracuj.pl credentials found for user")

    # Decrypt credentials (same AES-256-CBC as LinkedIn)
    try:
        email = decrypt_credential(
            creds["email_encrypted"],
            creds["email_iv"],
        )
        password = decrypt_credential(
            creds["password_encrypted"],
            creds["password_iv"],
        )
    except Exception as e:
        raise PracujAuthError(f"Failed to decrypt Pracuj credentials: {e}")

    logger.info(f"Logging into Pracuj.pl as {email[:3]}***")

    # Navigate to login page (with retry)
    nav_ok = False
    proxy_error = False
    for attempt in range(1, 4):
        try:
            await page.goto(PRACUJ_LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
            nav_ok = True
            break
        except Exception as nav_err:
            err_str = str(nav_err)
            logger.warning(f"Pracuj login page navigation attempt {attempt}/3 failed: {nav_err}")
            if "ERR_TUNNEL_CONNECTION_FAILED" in err_str or "ERR_PROXY" in err_str:
                proxy_error = True
            if attempt < 3:
                await asyncio.sleep(5)

    if not nav_ok:
        if proxy_error:
            raise PracujAuthError(
                "Connection error -- could not reach Pracuj.pl login page. "
                "Proxy may be down."
            )
        raise PracujAuthError("Could not reach Pracuj.pl login page after 3 attempts")

    await browser.human_delay(1.0, 2.0)

    # Handle Cloudflare challenge on login page
    if not await handle_cloudflare_challenge(browser, timeout=45000):
        raise PracujAuthError("Cloudflare challenge on login page could not be solved")

    # Dismiss cookie consent banner if present (GDPR)
    try:
        cookie_btn = page.locator(
            'button:has-text("Akceptuje"), '
            'button:has-text("Accept"), '
            'button:has-text("Zgadzam sie"), '
            'button[data-test="button-submitCookie"]'
        )
        if await cookie_btn.count() > 0:
            await cookie_btn.first.click()
            logger.info("Dismissed cookie consent banner")
            await browser.human_delay(0.5, 1.0)
    except Exception:
        pass

    # Fill email
    try:
        email_input = page.locator(
            'input[type="email"], '
            'input[name="Login"], '
            'input[data-test="login-input-email"], '
            'input[autocomplete="email"], '
            'input[autocomplete="username"]'
        )
        await email_input.first.wait_for(timeout=10000)
        await email_input.first.fill(email)
        logger.info("Filled email field")
        await browser.click_delay()
    except Exception as e:
        await browser.take_screenshot("pracuj_no_email_field")
        raise PracujAuthError(f"Could not find email field on Pracuj login page: {e}")

    # Click "Dalej" (Next) to proceed to password step
    try:
        dalej_btn = page.locator(
            'button:has-text("Dalej"), '
            'button[data-test="login-submit-email"], '
            'button[type="submit"]'
        )
        await dalej_btn.first.click()
        logger.info("Clicked Dalej (Next) button")
        await browser.human_delay(1.5, 3.0)
    except Exception as e:
        await browser.take_screenshot("pracuj_no_dalej_button")
        raise PracujAuthError(f"Could not find Dalej button on Pracuj login page: {e}")

    # Fill password (appears after clicking Dalej)
    try:
        password_input = page.locator(
            'input[type="password"], '
            'input[name="Password"], '
            'input[data-test="login-input-password"]'
        )
        await password_input.first.wait_for(timeout=10000)
        await password_input.first.fill(password)
        logger.info("Filled password field")
        await browser.click_delay()
    except Exception as e:
        await browser.take_screenshot("pracuj_no_password_field")
        raise PracujAuthError(f"Could not find password field on Pracuj login page: {e}")

    # Click submit
    try:
        submit_btn = page.locator(
            'button[type="submit"], '
            'button[data-test="login-submit"], '
            'button:has-text("Zaloguj")'
        )
        await submit_btn.first.click()
        logger.info("Clicked login submit button")
    except Exception as e:
        await browser.take_screenshot("pracuj_no_submit_button")
        raise PracujAuthError(f"Could not click submit button on Pracuj login page: {e}")

    # Wait for redirect / page load after login
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=15000)
    except Exception:
        pass
    await asyncio.sleep(2)

    # Verify login succeeded
    if await is_logged_in(browser):
        logger.info("Successfully logged into Pracuj.pl")
        return True

    # Check for error messages on the login page
    error_msg = "Unknown login error"
    try:
        error_el = page.locator(
            '[data-test="login-error"], '
            'div[role="alert"], '
            '.error-message, '
            'p[class*="error"], '
            'span[class*="error"]'
        )
        if await error_el.count() > 0:
            error_msg = await error_el.first.text_content() or error_msg
    except Exception:
        pass

    await browser.take_screenshot("pracuj_login_failed")
    raise PracujAuthError(f"Pracuj.pl login failed: {error_msg}")


async def report_auth_failure(run_id: str, error: str):
    """
    Report authentication failure back to the system.
    Updates the job run status to FAILED with the auth error message.
    """
    logger.error(f"Pracuj auth failure: {error}")
    await db.update_run_status(
        run_id, "FAILED",
        error_message=f"Pracuj.pl auth error: {error}",
    )


async def clear_pracuj_session(user_id: str):
    """
    Clear Pracuj session data by removing the user browser profile.
    Forces re-login on next run.

    Note: Since sessions are stored in the shared persistent browser context
    (browser_profiles_dir / user_id), this clears ALL platform sessions for
    the user. Use with caution -- prefer letting expired sessions fall through
    to the login flow naturally.
    """
    profile_dir = os.path.join(settings.browser_profiles_dir, user_id)
    if os.path.exists(profile_dir):
        shutil.rmtree(profile_dir)
        logger.info(f"Cleared browser profile for user {user_id} (all sessions)")


MAX_PROXY_ROTATIONS = 2


async def ensure_logged_in(
    browser: BrowserEngine,
    user_id: str,
    run_id: str = "",
) -> bool:
    """
    Ensure user is logged into Pracuj.pl.
    First checks if already logged in (persistent context may have cookies).
    If not, attempts credential login.

    On proxy tunnel failure (dead IP), rotates to a new proxy session and retries.
    Uses run_id to update the user-visible run status during recovery.

    Returns True if logged in.
    Raises PracujAuthError if login fails.
    """
    rotation_attempt = 0

    while True:
        page = browser.page

        # Navigate to Pracuj.pl to check login state (with retry)
        nav_ok = False
        proxy_error = False
        for attempt in range(1, 4):
            try:
                await page.goto(PRACUJ_BASE_URL, wait_until="domcontentloaded", timeout=45000)
                nav_ok = True
                break
            except Exception as nav_err:
                err_str = str(nav_err)
                logger.warning(f"Pracuj.pl navigation attempt {attempt}/3 failed: {nav_err}")
                if any(sig in err_str for sig in (
                    "ERR_TUNNEL_CONNECTION_FAILED", "ERR_PROXY",
                    "ERR_CONNECTION_RESET", "ERR_TIMED_OUT",
                )):
                    proxy_error = True
                if attempt < 3:
                    await asyncio.sleep(5)

        # Handle Cloudflare on the landing page
        if nav_ok:
            await handle_cloudflare_challenge(browser, timeout=30000)

        if not nav_ok and proxy_error and browser.is_residential_proxy and rotation_attempt < MAX_PROXY_ROTATIONS:
            rotation_attempt += 1
            logger.warning(
                f"Proxy tunnel dead -- rotating to new IP "
                f"(attempt {rotation_attempt}/{MAX_PROXY_ROTATIONS})"
            )
            if run_id:
                try:
                    await db.update_run_status(
                        run_id, "RUNNING",
                        error_message=(
                            f"Proxy IP unreachable -- switching to a new IP "
                            f"(attempt {rotation_attempt}/{MAX_PROXY_ROTATIONS})..."
                        ),
                    )
                except Exception:
                    pass
            await browser.relaunch_with_new_proxy()
            continue

        if not nav_ok:
            if proxy_error:
                raise PracujAuthError(
                    "Connection error -- could not reach Pracuj.pl after multiple proxy rotations. "
                    "Please try again in a few minutes or contact support."
                )
            raise PracujAuthError("Could not reach Pracuj.pl after all navigation attempts")

        # Clear recovery status message
        if rotation_attempt > 0 and run_id:
            try:
                await db.update_run_status(run_id, "RUNNING", error_message=None)
            except Exception:
                pass

        break  # Navigation succeeded

    await browser.human_delay(1.5, 3.0)

    # Check if already logged in
    if await is_logged_in(browser):
        logger.info("Already logged into Pracuj.pl via persistent session")
        return True

    # Attempt login with credentials
    logger.info("Not logged into Pracuj.pl -- attempting credential login")
    success = await login(browser, user_id)

    if success:
        await browser.human_delay(2.0, 4.0)

    return success
