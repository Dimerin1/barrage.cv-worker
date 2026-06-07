"""
LinkedIn authentication — login check + credential login.

Ported from runAiBot.py's is_logged_in_LN() and login_LN():
- Check if already logged in via URL or page element detection
- Login using encrypted credentials from DB
- Wait for successful redirect to /feed/

Per browser-automation skill:
- Uses Playwright's locator API with role/text selectors (auto-wait)
- No arbitrary sleeps — relies on Playwright's built-in waiting
"""

import asyncio
import logging
from typing import Optional

from app.browser import BrowserEngine
from app.crypto import decrypt_credential
from app.captcha import solve_recaptcha
from app import db

logger = logging.getLogger("worker.linkedin_auth")

LINKEDIN_LOGIN_URL = "https://www.linkedin.com/login?lang=en"
LINKEDIN_FEED_URL = "https://www.linkedin.com/feed/"


async def is_logged_in(browser: BrowserEngine) -> bool:
    """
    Check if user is currently logged into LinkedIn.

    Uses language-independent selectors so it works on any locale
    (Polish proxy serves "Zaloguj się" instead of "Sign in", etc.).
    """
    page = browser.page
    current_url = page.url

    # Already on the feed → logged in
    if "linkedin.com/feed" in current_url:
        logger.info("Already on LinkedIn feed — logged in")
        return True

    # --- NEGATIVE checks (language-independent HTML attributes) ---

    # Check for login form inputs (session_key / session_password are never translated)
    try:
        login_input = page.locator('input#session_key, input[name="session_key"]')
        if await login_input.count() > 0:
            logger.info("Found session_key input — not logged in (login form present)")
            return False
    except Exception:
        pass

    # Check for sign-in button by type="submit" inside a login form
    try:
        login_form = page.locator('form[action*="login"], form[action*="session"], form.login-form')
        if await login_form.count() > 0:
            logger.info("Found login form — not logged in")
            return False
    except Exception:
        pass

    # Check for sign-in link/button (English fallback — works for en locales)
    try:
        sign_in = page.get_by_role("link", name="Sign in")
        if await sign_in.count() > 0:
            logger.info("Found 'Sign in' link — not logged in")
            return False
    except Exception:
        pass

    try:
        join_now = page.get_by_role("link", name="Join now")
        if await join_now.count() > 0:
            logger.info("Found 'Join now' link — not logged in")
            return False
    except Exception:
        pass

    # --- POSITIVE check: verify /feed/ is accessible ---
    # If no negative indicators found, confirm by trying to load the feed.
    # A logged-in session stays on /feed/; a logged-out one redirects to /login/.
    try:
        await page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=15000)
        await asyncio.sleep(2)
        final_url = page.url
        if "feed" in final_url:
            logger.info("Positive check passed — /feed/ loaded successfully, logged in")
            return True
        else:
            logger.info(f"Positive check failed — /feed/ redirected to {final_url}, not logged in")
            return False
    except Exception as e:
        logger.warning(f"Positive check failed (navigation error): {e}")
        return False


async def login(browser: BrowserEngine, user_id: str) -> bool:
    """
    Login to LinkedIn using encrypted credentials from the database.

    Returns True if login successful, False otherwise.
    """
    page = browser.page

    # Get encrypted credentials from DB
    creds = await db.get_linkedin_credentials(user_id)
    if not creds:
        logger.error(f"No LinkedIn credentials found for user {user_id}")
        return False

    # Decrypt credentials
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
        logger.error(f"Failed to decrypt credentials: {e}")
        return False

    logger.info(f"Logging into LinkedIn as {email[:3]}***")

    # Navigate to login page (with retry)
    nav_ok = False
    proxy_error = False
    for attempt in range(1, 4):
        try:
            await page.goto(LINKEDIN_LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
            nav_ok = True
            break
        except Exception as nav_err:
            err_str = str(nav_err)
            logger.warning(f"Login page navigation attempt {attempt}/3 failed: {nav_err}")
            if "ERR_TUNNEL_CONNECTION_FAILED" in err_str or "ERR_PROXY" in err_str:
                proxy_error = True
            if attempt < 3:
                await asyncio.sleep(5)
    if not nav_ok:
        if proxy_error:
            raise RuntimeError("Connection error — we couldn't reach LinkedIn. Please try again in a few minutes or contact support if the issue persists.")
        logger.error("Could not reach LinkedIn login page after 3 attempts")
        return False
    await browser.human_delay(1.0, 2.0)

    # Dismiss cookie consent banner if present (GDPR overlay blocks login form in EU)
    try:
        cookie_btn = page.locator('button[action-type="ACCEPT"], button:has-text("Accept"), button:has-text("Akceptuję"), button:has-text("Reject"), button:has-text("Odrzuć")')
        if await cookie_btn.count() > 0:
            await cookie_btn.first.click()
            logger.info("Dismissed cookie consent banner")
            await browser.human_delay(0.5, 1.0)
    except Exception:
        pass

    # Fill username — try #username first (classic layout), fall back to broader selectors (new layout)
    try:
        username_input = page.locator('#username, input[name="session_key"], input[autocomplete="username"], input[type="text"][autocomplete="email"]')
        if await username_input.count() == 0:
            # New LinkedIn layout: find first visible text/email input in the login form
            username_input = page.locator('input[type="text"], input[type="email"]').first
        await username_input.first.wait_for(timeout=10000)
        await username_input.first.fill(email)
        logger.info("Filled username field")
        await browser.click_delay()
    except Exception as e:
        logger.error(f"Couldn't find username field: {e}")
        await browser.take_screenshot("login_no_username_field")
        return False

    # Fill password — try #password first, fall back to broader selectors
    try:
        password_input = page.locator('#password, input[name="session_password"], input[autocomplete="current-password"], input[type="password"]')
        await password_input.first.wait_for(timeout=5000)
        await password_input.first.fill(password)
        logger.info("Filled password field")
        await browser.click_delay()
    except Exception as e:
        logger.error(f"Couldn't find password field: {e}")
        await browser.take_screenshot("login_no_password_field")
        return False

    # Click sign in button (language-independent — login page has exactly one submit button)
    try:
        sign_in_btn = page.locator('button[type="submit"]')
        await sign_in_btn.first.click()
    except Exception as e:
        logger.error(f"Couldn't click sign in button: {e}")
        return False

    # Wait for redirect to feed (indicates successful login)
    try:
        await page.wait_for_url("**/feed/**", timeout=30000)
        logger.info("Login successful!")
        return True
    except Exception:
        pass

    # Check current state after login attempt
    current = page.url
    logger.info("Post-login URL: %s" % current)

    # --- CASE 1: Security challenge (CAPTCHA) ---
    if "checkpoint" in current or "challenge" in current:
        logger.warning("Security challenge detected — attempting CAPTCHA solve")
        await browser.take_screenshot("security_challenge")

        # First: check if this is actually a PIN/verify page, not a CAPTCHA
        # LinkedIn URLs like /checkpoint/challenge/verify are PIN pages
        is_pin_page = "verify" in current
        if not is_pin_page:
            try:
                pin_input = page.locator('input[name="pin"], input#input__email_verification_pin, input[type="text"][name*="pin"], input[type="number"]')
                if await pin_input.count() > 0:
                    is_pin_page = True
            except Exception:
                pass

        if is_pin_page:
            logger.info("Challenge page is actually a PIN verification page — skipping CAPTCHA")
            # Fall through to CASE 3 (PIN handling) below
        else:
            MAX_CAPTCHA_ATTEMPTS = 3
            captcha_solved = False

            for captcha_attempt in range(1, MAX_CAPTCHA_ATTEMPTS + 1):
                # Before each attempt, re-check if we've transitioned to a PIN page
                current = page.url
                if "verify" in current:
                    logger.info("Transitioned to PIN page during CAPTCHA loop — proceeding")
                    captcha_solved = True
                    break

                logger.info("CAPTCHA solve attempt %d/%d" % (captcha_attempt, MAX_CAPTCHA_ATTEMPTS))

                try:
                    solved = await solve_recaptcha(page)
                except Exception as e:
                    logger.error("CAPTCHA solve crashed on attempt %d: %s" % (captcha_attempt, str(e)))
                    solved = False

                if solved:
                    # Verify we actually progressed
                    try:
                        await page.wait_for_load_state("domcontentloaded", timeout=10000)
                    except Exception:
                        pass
                    await asyncio.sleep(2)
                    current = page.url
                    logger.info("Post-CAPTCHA URL (attempt %d): %s" % (captcha_attempt, current))
                    await browser.take_screenshot("post_captcha_attempt_%d" % captcha_attempt)

                    if "feed" in current:
                        captcha_solved = True
                        break
                    if "verify" in current:
                        # Progressed to PIN verification page (URL still has /challenge/ but has /verify)
                        logger.info("CAPTCHA solved — transitioned to PIN page")
                        captcha_solved = True
                        break
                    if "checkpoint" not in current and "challenge" not in current:
                        # Left challenge page entirely
                        captcha_solved = True
                        break
                    logger.warning("CAPTCHA token accepted but still on challenge page — retrying")

                if captcha_attempt < MAX_CAPTCHA_ATTEMPTS:
                    logger.info("Waiting before CAPTCHA retry...")
                    await asyncio.sleep(5)
                    # Refresh the challenge page to get a fresh CAPTCHA widget
                    try:
                        await page.reload(wait_until="domcontentloaded", timeout=30000)
                        await asyncio.sleep(2)
                    except Exception as e:
                        logger.warning("Failed to reload challenge page: %s" % str(e))

            if not captcha_solved:
                logger.error("Failed to solve CAPTCHA after %d attempts" % MAX_CAPTCHA_ATTEMPTS)
                await browser.take_screenshot("captcha_all_attempts_failed")
                return False

        current = page.url
        logger.info("Challenge resolved — continuing at: %s" % current)

    # --- CASE 2: Already on feed → success ---
    if "feed" in current:
        logger.info("Login successful (on feed)!")
        return True

    # --- CASE 3: Email/SMS verification PIN page ---
    if any(x in current for x in ["verification", "verify", "pin", "challenge"]):
        logger.warning("Verification step detected at: %s" % current)
        await browser.take_screenshot("verification_page")

        MAX_PIN_ATTEMPTS = 3

        for attempt in range(1, MAX_PIN_ATTEMPTS + 1):
            logger.info("PIN attempt %d/%d" % (attempt, MAX_PIN_ATTEMPTS))

            # Check if there's a PIN input field
            try:
                pin_input = page.locator('input[name="pin"], input#input__email_verification_pin, input[type="text"][name*="pin"], input[type="number"]')
                pin_count = await pin_input.count()
                if pin_count == 0:
                    logger.info("No PIN input found on page")
                    break

                logger.warning("PIN input found — requesting code from dashboard (attempt %d)" % attempt)

                # Create a verification request in the DB for the dashboard to show
                await db.create_verification_request(user_id)
                logger.info("Verification request created — waiting for user to enter PIN via dashboard...")

                # Poll DB for user-submitted PIN (up to 5 minutes)
                pin_code = await db.poll_verification_pin(user_id, timeout=300, interval=3)

                if not pin_code:
                    logger.error("PIN verification timed out — user didn't enter code in 5 minutes")
                    await browser.take_screenshot("pin_timeout")
                    break

                logger.info("PIN received from dashboard: %s" % pin_code)

                # Clear any previous value and fill the PIN
                await pin_input.first.clear()
                await pin_input.first.fill(pin_code)
                await browser.click_delay()

                # Click the submit/verify button
                verify_btn = page.locator(', '.join([
                    'button[type="submit"]',
                    'button:has-text("Verify")', 'button:has-text("Submit")',
                    'button:has-text("Zweryfikuj")', 'button:has-text("Wyślij")',   # Polish
                    'button:has-text("Verificar")', 'button:has-text("Enviar")',    # Spanish/Portuguese
                    'button:has-text("Vérifier")', 'button:has-text("Envoyer")',    # French
                    'button:has-text("Bestätigen")', 'button:has-text("Absenden")', # German
                ]))
                if await verify_btn.count() > 0:
                    await verify_btn.first.click()
                    logger.info("PIN submitted — waiting for redirect...")

                    # Wait up to 30s for navigation away from the challenge page
                    for _wait in range(15):
                        await asyncio.sleep(2)
                        current = page.url
                        if "checkpoint" not in current and "challenge" not in current:
                            logger.info("PIN accepted — redirected to: %s" % current)
                            break
                    else:
                        logger.warning("Still on challenge page after PIN submit — checking further...")

                # Wait for page to settle
                await asyncio.sleep(3)

                # Check if we left the challenge page (any non-challenge URL = success)
                current_url = page.url
                is_on_challenge = "checkpoint" in current_url or "challenge" in current_url
                is_on_linkedin = "linkedin.com" in current_url

                if is_on_linkedin and not is_on_challenge:
                    logger.info("Login successful after PIN! (landed on: %s)" % current_url)
                    await db.complete_verification(user_id)
                    # Navigate to feed to ensure we're in the right place
                    try:
                        await page.goto("https://www.linkedin.com/feed/", timeout=20000, wait_until="domcontentloaded")
                    except Exception:
                        pass
                    return True

                if "feed" in current_url:
                    logger.info("Login successful after PIN!")
                    await db.complete_verification(user_id)
                    return True

                # Check for "invalid code" error — notify user and let them re-enter
                invalid_detected = False
                try:
                    error_text = await page.locator('div[role="alert"], .error, .alert-error, p[class*="error"]').text_content(timeout=3000)
                    if error_text and ("isn't valid" in error_text.lower() or "not valid" in error_text.lower()):
                        invalid_detected = True
                except Exception:
                    pass

                if not invalid_detected:
                    # Also check by looking for the error text anywhere on the page
                    try:
                        page_text = await page.inner_text("body", timeout=3000)
                        if "isn't valid" in page_text.lower() or "not valid" in page_text.lower():
                            invalid_detected = True
                    except Exception:
                        pass

                if invalid_detected:
                    logger.warning("LinkedIn says code is invalid — asking user to re-enter (attempt %d/%d)" % (attempt, MAX_PIN_ATTEMPTS))
                    await browser.take_screenshot("pin_invalid_attempt_%d" % attempt)
                    # Reset to PENDING with error message so banner shows again with error
                    await db.reset_verification_with_message(user_id, "Code was incorrect — please check your email and re-enter the latest code")
                    continue  # Poll for new PIN in next loop iteration

                logger.error("PIN submitted but login didn't complete — at: %s" % page.url)
                await browser.take_screenshot("pin_submit_failed")
                await db.complete_verification(user_id)
                break

            except Exception as e:
                logger.debug("PIN detection error: %s" % str(e))
                break

        # Cleanup any remaining verification request
        await db.complete_verification(user_id)

    logger.error("Login failed — ended up at: %s" % page.url)
    await browser.take_screenshot("login_failed")
    return False


MAX_PROXY_ROTATIONS = 2  # Max times to rotate proxy session before giving up


async def ensure_logged_in(browser: BrowserEngine, user_id: str, run_id: str = "") -> bool:
    """
    Ensure user is logged into LinkedIn.
    First checks if already logged in (persistent context may have cookies).
    If not, attempts credential login.

    On proxy tunnel failure (dead IP), rotates to a new proxy session and retries.
    Uses run_id to update the user-visible run status during recovery.

    Returns True if logged in, False if login failed.
    """
    rotation_attempt = 0

    while True:
        page = browser.page

        # Navigate to LinkedIn to check login state (with retry)
        nav_ok = False
        proxy_error = False
        for attempt in range(1, 4):
            try:
                await page.goto("https://www.linkedin.com/", wait_until="domcontentloaded", timeout=45000)
                nav_ok = True
                break
            except Exception as nav_err:
                err_str = str(nav_err)
                logger.warning(f"LinkedIn navigation attempt {attempt}/3 failed: {nav_err}")
                if any(sig in err_str for sig in ("ERR_TUNNEL_CONNECTION_FAILED", "ERR_PROXY", "ERR_CONNECTION_RESET", "ERR_TIMED_OUT")):
                    proxy_error = True
                if attempt < 3:
                    await asyncio.sleep(5)

        if not nav_ok and proxy_error and browser.is_residential_proxy and rotation_attempt < MAX_PROXY_ROTATIONS:
            # Dead proxy IP — rotate session and retry with new IP
            rotation_attempt += 1
            logger.warning(
                f"Proxy tunnel dead — rotating to new IP (attempt {rotation_attempt}/{MAX_PROXY_ROTATIONS})"
            )

            # Update the run status so the user sees what's happening instead of "Failed"
            if run_id:
                try:
                    await db.update_run_status(
                        run_id, "RUNNING",
                        error_message=f"Proxy IP unreachable — switching to a new IP (attempt {rotation_attempt}/{MAX_PROXY_ROTATIONS})..."
                    )
                except Exception:
                    pass  # Don't let status update failure block recovery

            await browser.relaunch_with_new_proxy()
            continue  # Retry navigation with new proxy

        if not nav_ok:
            logger.error("Could not reach LinkedIn after all attempts")
            if proxy_error:
                raise RuntimeError(
                    "Connection error — we couldn't reach LinkedIn after multiple proxy rotations. "
                    "Please try again in a few minutes or contact support if the issue persists."
                )
            return False

        # Clear any recovery status message now that we're connected
        if rotation_attempt > 0 and run_id:
            try:
                await db.update_run_status(run_id, "RUNNING", error_message=None)
            except Exception:
                pass

        break  # Navigation succeeded — proceed to login check

    await browser.human_delay(1.5, 3.0)

    # Check if already logged in
    if await is_logged_in(browser):
        logger.info("Already logged in via persistent session")
        return True

    # Attempt login with credentials
    logger.info("Not logged in — attempting credential login")
    success = await login(browser, user_id)

    if success:
        # Small wait after login before proceeding
        await browser.human_delay(2.0, 4.0)

    return success
