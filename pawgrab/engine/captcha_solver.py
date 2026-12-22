from __future__ import annotations

import asyncio
from urllib.parse import urlparse

import structlog

from pawgrab.config import settings

logger = structlog.get_logger()
_HTTP_TIMEOUT = 30


class CaptchaSolver:
    def __init__(self):
        self._provider = settings.captcha_provider
        self._api_key = settings.captcha_api_key

    @property
    def available(self) -> bool:
        return bool(self._api_key and self._provider)

    _SITE_KEY_CAPTCHAS = {
        "recaptcha": ("googlekey", "ReCaptchaV2TaskProxyLess"),
        "hcaptcha": ("sitekey", "HCaptchaTaskProxyLess"),
        "turnstile": ("sitekey", "AntiTurnstileTaskProxyLess"),
    }

    async def solve_site_key(self, captcha_type: str, site_key: str, page_url: str) -> str | None:
        """Solve a CAPTCHA widget.
        @param captcha_type str - recaptcha, hcaptcha or turnstile
        @return str | None - the token to submit
        """
        if not self.available or captcha_type not in self._SITE_KEY_CAPTCHAS:
            return None
        key_param, task_type = self._SITE_KEY_CAPTCHAS[captcha_type]
        if self._provider == "2captcha":
            return await self._solve_2captcha(captcha_type, {key_param: site_key, "pageurl": page_url})
        if self._provider == "capsolver":
            return await self._solve_capsolver(task_type, {"websiteKey": site_key, "websiteURL": page_url})
        return None

    _CAPSOLVER_TASKS = {
        "datadome": "DatadomeSliderTask",
        "imperva": "AntiImpervaTask",
        "aws_waf": "AntiAwsWafTask",
    }
    _2CAPTCHA_METHODS = {
        "datadome": "datadome",
        "aws_waf": "amazon_waf",
    }

    async def solve_cookie_challenge(
        self,
        challenge_type: str,
        *,
        page_url: str,
        captcha_url: str | None = None,
        user_agent: str | None = None,
        proxy: str | None = None,
    ) -> str | None:
        """Solve a cookie-based anti-bot challenge.
        @return str | None - the cookie or token to set
        """
        if not self.available:
            return None
        params: dict = {name: value for name, value in (("userAgent", user_agent), ("proxy", proxy)) if value}
        if self._provider == "capsolver":
            task_type = self._CAPSOLVER_TASKS.get(challenge_type)
            if not task_type:
                logger.info("capsolver_no_task_for_vendor", vendor=challenge_type)
                return None
            params["websiteURL"] = page_url
            if captcha_url:
                params["captchaUrl"] = captcha_url
            return await self._solve_capsolver(task_type, params)
        if self._provider == "2captcha":
            method = self._2CAPTCHA_METHODS.get(challenge_type)
            if not method:
                logger.info("2captcha_no_method_for_vendor", vendor=challenge_type)
                return None
            params["pageurl"] = page_url
            if captcha_url:
                params["captcha_url"] = captcha_url
            return await self._solve_2captcha(method, params)
        return None

    async def _solve_2captcha(self, method: str, params: dict) -> str | None:
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(timeout=_HTTP_TIMEOUT) as session:
                submit_data = {"key": self._api_key, "method": method, "json": 1, **params}
                resp = await session.post("https://2captcha.com/in.php", data=submit_data, timeout=_HTTP_TIMEOUT)
                result = resp.json()
                if result.get("status") != 1:
                    logger.warning("2captcha_submit_failed", error=result.get("request"))
                    return None
                task_id = result["request"]
                for _ in range(24):
                    await asyncio.sleep(5)
                    resp = await session.get(
                        f"https://2captcha.com/res.php?key={self._api_key}&action=get&id={task_id}&json=1",
                        timeout=_HTTP_TIMEOUT,
                    )
                    result = resp.json()
                    if result.get("status") == 1:
                        logger.info("2captcha_solved", method=method)
                        return result["request"]
                    if result.get("request") != "CAPCHA_NOT_READY":
                        logger.warning("2captcha_error", error=result.get("request"))
                        return None
                logger.warning("2captcha_timeout", method=method)
                return None
        except Exception as exc:
            logger.error("2captcha_failed", error=str(exc))
            return None

    async def _solve_capsolver(self, task_type: str, params: dict) -> str | None:
        try:
            from curl_cffi.requests import AsyncSession

            async with AsyncSession(timeout=_HTTP_TIMEOUT) as session:
                payload = {
                    "clientKey": self._api_key,
                    "task": {"type": task_type, **params},
                }
                resp = await session.post(
                    "https://api.capsolver.com/createTask",
                    json=payload,
                    timeout=_HTTP_TIMEOUT,
                )
                result = resp.json()
                if result.get("errorId", 0) != 0:
                    logger.warning("capsolver_submit_failed", error=result.get("errorDescription"))
                    return None
                task_id = result["taskId"]
                for _ in range(24):
                    await asyncio.sleep(5)
                    resp = await session.post(
                        "https://api.capsolver.com/getTaskResult",
                        json={"clientKey": self._api_key, "taskId": task_id},
                        timeout=_HTTP_TIMEOUT,
                    )
                    result = resp.json()
                    status = result.get("status")
                    if status == "ready":
                        solution = result.get("solution", {})
                        token = solution.get("gRecaptchaResponse") or solution.get("token") or solution.get("cookie")
                        logger.info("capsolver_solved", task_type=task_type)
                        return token
                    if status == "failed":
                        logger.warning("capsolver_failed", error=result.get("errorDescription"))
                        return None
                logger.warning("capsolver_timeout", task_type=task_type)
                return None
        except Exception as exc:
            logger.error("capsolver_failed", error=str(exc))
            return None


_solver: CaptchaSolver | None = None


def get_solver() -> CaptchaSolver:
    global _solver
    if _solver is None:
        _solver = CaptchaSolver()
    return _solver


async def solve_captcha_on_page(page, url: str, challenge_type: str) -> bool:
    """Solve the CAPTCHA on a page and put the token into it."""
    solver = get_solver()
    if not solver.available:
        return False
    try:
        site_key = await page.evaluate("""() => {
            const keyOf = el => el && (el.getAttribute('data-sitekey') || el.dataset.sitekey);
            const hEl = document.querySelector('.h-captcha[data-sitekey]');
            if (hEl) return {type: 'hcaptcha', key: keyOf(hEl)};
            const hAttr = document.querySelector('[data-hcaptcha-sitekey]');
            if (hAttr) return {type: 'hcaptcha', key: hAttr.getAttribute('data-hcaptcha-sitekey')};
            const tEl = document.querySelector('.cf-turnstile[data-sitekey]');
            if (tEl) return {type: 'turnstile', key: keyOf(tEl)};
            if (window._cf_chl_opt && window._cf_chl_opt.chlApiSitekey)
                return {type: 'turnstile', key: window._cf_chl_opt.chlApiSitekey};
            const rEl = document.querySelector('.g-recaptcha[data-sitekey]');
            if (rEl) return {type: 'recaptcha', key: keyOf(rEl)};
            const bare = document.querySelector('[data-sitekey]');
            if (bare) {
                const key = keyOf(bare);
                if (document.querySelector('iframe[src*="hcaptcha.com"]')) return {type: 'hcaptcha', key};
                if (document.querySelector('iframe[src*="challenges.cloudflare.com"]')) return {type: 'turnstile', key};
                return {type: 'recaptcha', key};
            }
            return null;
        }""")
        if not site_key:
            logger.debug("no_captcha_sitekey_found", url=url)
            return False
        captcha_type = site_key["type"]
        token = await solver.solve_site_key(captcha_type, site_key["key"], url)
        if not token:
            return False
        await page.evaluate(
            """(token) => {
            const textarea = document.getElementById('g-recaptcha-response');
            if (textarea) { textarea.value = token; textarea.style.display = 'block'; }
            const hTextarea = document.querySelector('[name="h-captcha-response"]');
            if (hTextarea) { hTextarea.value = token; }
            const cfInput = document.querySelector('[name="cf-turnstile-response"]');
            if (cfInput) { cfInput.value = token; }
            if (window.___grecaptcha_cfg) {
                const clients = window.___grecaptcha_cfg.clients;
                for (const id in clients) {
                    const client = clients[id];
                    if (client && client.callback) client.callback(token);
                }
            }
        }""",
            token,
        )
        await asyncio.sleep(1)
        logger.info("captcha_solved_and_injected", url=url, type=captcha_type)
        return True
    except Exception as exc:
        logger.warning("captcha_solve_failed", url=url, error=str(exc))
        return False


_COOKIE_CHALLENGE_URL_JS = """() => {
    const sel = [
        'script[src*="captcha-delivery.com"]',
        'script[src*="datadome"]',
        'iframe[src*="captcha-delivery.com"]',
        'script[src*="imperva"]',
        'script[src*="incapsula"]',
    ];
    for (const s of sel) {
        const el = document.querySelector(s);
        if (el) return el.src;
    }
    return null;
}"""


async def solve_cookie_challenge_on_page(page, url: str, challenge_type: str, *, proxy: str | None = None) -> bool:
    """Solve a cookie-based challenge, set the cookie and reload the page.
    @return bool - whether the challenge is gone; False for vendors the provider cannot solve
    """
    solver = get_solver()
    if not solver.available:
        return False
    try:
        user_agent = await page.evaluate("() => navigator.userAgent")
        captcha_url = await page.evaluate(_COOKIE_CHALLENGE_URL_JS)
        cookie_or_token = await solver.solve_cookie_challenge(
            challenge_type,
            page_url=url,
            captcha_url=captcha_url,
            user_agent=user_agent,
            proxy=proxy,
        )
        if not cookie_or_token:
            return False
        if challenge_type == "aws_waf":
            await page.evaluate(
                """(tok) => {
                    const el = document.querySelector('[name="awswaf-response"], #awswaf-response');
                    if (el) el.value = tok;
                    window.awsWafCookieDomainList && (window.__awswaf_token = tok);
                }""",
                cookie_or_token,
            )
        else:
            name, _, rest = cookie_or_token.partition("=")
            value = rest.split(";")[0] if rest else ""
            if name and value:
                await page.context.add_cookies([{"name": name.strip(), "value": value.strip(), "url": url}])
            else:
                cookie_name = {"datadome": "datadome", "imperva": "visid_incap"}.get(challenge_type)
                if cookie_name:
                    domain = urlparse(url).hostname or ""
                    await page.context.add_cookies([{"name": cookie_name, "value": cookie_or_token, "domain": domain, "path": "/"}])
        try:
            await page.reload(wait_until="domcontentloaded", timeout=20_000)
        except Exception:
            pass
        html = await page.content()
        cleared = challenge_type.replace("_", "") not in html.lower() and "captcha-delivery" not in html.lower()
        logger.info("cookie_challenge_attempted", url=url, type=challenge_type, cleared=cleared)
        return cleared
    except Exception as exc:
        logger.warning("cookie_challenge_solve_failed", url=url, type=challenge_type, error=str(exc))
        return False
