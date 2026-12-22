from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import pawgrab.engine.captcha_solver as mod
from pawgrab.engine.captcha_solver import CaptchaSolver, get_solver, solve_cookie_challenge_on_page


def _make_solver(provider="", api_key=""):
    s = CaptchaSolver.__new__(CaptchaSolver)
    s._provider = provider
    s._api_key = api_key
    return s


def _http(posts, gets=()):
    session = AsyncMock()
    session.__aenter__.return_value = session
    for method, bodies in ((session.post, posts), (session.get, gets)):
        method.side_effect = [MagicMock(json=MagicMock(return_value=body)) for body in bodies]
    return patch("curl_cffi.requests.AsyncSession", return_value=session)


class TestAvailability:
    @pytest.mark.parametrize(
        "provider,api_key",
        [
            ("", ""),
            ("", "somekey"),
            ("2captcha", ""),
        ],
    )
    def test_unavailable(self, provider, api_key):
        assert _make_solver(provider, api_key).available is False

    def test_available_with_key_and_provider(self):
        assert _make_solver("2captcha", "somekey").available is True


@pytest.mark.parametrize(
    "captcha_type",
    ["recaptcha", "hcaptcha", "turnstile"],
)
async def test_returns_none_when_unavailable(captcha_type):
    assert await _make_solver().solve_site_key(captcha_type, "site_key", "https://example.com") is None


class TestTwoCaptcha:
    @pytest.fixture
    def solver(self):
        return _make_solver("2captcha", "test_api_key")

    async def test_solve_recaptcha_success(self, solver):
        http = _http([{"status": 1, "request": "task123"}], [{"status": 1, "request": "token_value"}])
        with patch("pawgrab.engine.captcha_solver.asyncio.sleep", new_callable=AsyncMock), http:
            result = await solver.solve_site_key("recaptcha", "site_key", "https://example.com")
        assert result == "token_value"

    async def test_submit_failure_returns_none(self, solver):
        http = _http([{"status": 0, "request": "ERROR_WRONG_KEY"}])
        with http:
            result = await solver.solve_site_key("recaptcha", "site_key", "https://example.com")
        assert result is None

    async def test_exception_returns_none(self, solver):
        with patch("curl_cffi.requests.AsyncSession", side_effect=Exception("network error")):
            assert await solver._solve_2captcha("recaptcha", {}) is None


class TestCapSolver:
    @pytest.fixture
    def solver(self):
        return _make_solver("capsolver", "test_api_key")

    async def test_solve_success(self, solver):
        http = _http([{"errorId": 0, "taskId": "task_abc"}, {"status": "ready", "solution": {"gRecaptchaResponse": "capsolver_token"}}])
        with patch("pawgrab.engine.captcha_solver.asyncio.sleep", new_callable=AsyncMock), http:
            result = await solver.solve_site_key("recaptcha", "site_key", "https://example.com")
        assert result == "capsolver_token"

    async def test_submit_error_returns_none(self, solver):
        http = _http([{"errorId": 1, "errorDescription": "Invalid API key"}])
        with http:
            assert await solver._solve_capsolver("ReCaptchaV2TaskProxyLess", {}) is None

    async def test_exception_returns_none(self, solver):
        with patch("curl_cffi.requests.AsyncSession", side_effect=RuntimeError("fail")):
            assert await solver._solve_capsolver("HCaptchaTaskProxyLess", {}) is None


def test_get_solver_returns_singleton():
    mod._solver = None
    s1 = get_solver()
    s2 = get_solver()
    assert s1 is s2
    mod._solver = None


async def test_solve_cookie_challenge_capsolver_datadome():
    solver = _make_solver("capsolver", "k")
    solver._solve_capsolver = AsyncMock(return_value="datadome=COOKIEVAL")
    out = await solver.solve_cookie_challenge("datadome", page_url="https://x.com", captcha_url="https://captcha-delivery.com/c", user_agent="UA")
    assert out == "datadome=COOKIEVAL"
    task_type = solver._solve_capsolver.await_args.args[0]
    assert task_type == "DatadomeSliderTask"


async def test_solve_cookie_challenge_unsupported_vendor_returns_none():
    solver = _make_solver("capsolver", "k")

    assert await solver.solve_cookie_challenge("perimeterx", page_url="https://x.com") is None


async def test_solve_cookie_challenge_2captcha_awswaf():
    solver = _make_solver("2captcha", "k")
    solver._solve_2captcha = AsyncMock(return_value="TOKEN123")
    out = await solver.solve_cookie_challenge("aws_waf", page_url="https://x.com", user_agent="UA")
    assert out == "TOKEN123"
    assert solver._solve_2captcha.await_args.args[0] == "amazon_waf"


async def test_solve_cookie_challenge_on_page_sets_cookie_and_reloads():
    page = MagicMock()
    page.evaluate = AsyncMock(side_effect=["UA-string", "https://captcha-delivery.com/x"])
    page.context.add_cookies = AsyncMock()
    page.reload = AsyncMock()
    page.content = AsyncMock(return_value="<html><body>real content</body></html>")
    fake_solver = MagicMock(available=True, solve_cookie_challenge=AsyncMock(return_value="datadome=XYZ"))
    with patch("pawgrab.engine.captcha_solver.get_solver", return_value=fake_solver):
        ok = await solve_cookie_challenge_on_page(page, "https://x.com/p", "datadome")
    assert ok is True
    page.context.add_cookies.assert_awaited_once()
    cookie = page.context.add_cookies.await_args.args[0][0]
    assert cookie["name"] == "datadome" and cookie["value"] == "XYZ"
    page.reload.assert_awaited_once()
