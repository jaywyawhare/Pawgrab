import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from pawgrab.engine import fetcher
from pawgrab.engine.actions import run_actions
from pawgrab.engine.fetcher import fetch_page
from pawgrab.models.scrape import ActionType, PageAction, ScrapeRequest


class TestPageActionModel:
    @pytest.mark.parametrize(
        "fields",
        [
            {"type": "click"},
            {"type": "type", "selector": "input"},
            {"type": "type", "text": "hello"},
            {"type": "scroll"},
            {"type": "wait"},
            {"type": "wait_for"},
            {"type": "execute_js"},
        ],
    )
    def test_missing_field_is_refused(self, fields):
        with pytest.raises(ValidationError):
            PageAction(**fields)

    def test_click_valid(self):
        a = PageAction(type=ActionType.CLICK, selector="button.submit")
        assert a.selector == "button.submit"

    def test_type_valid(self):
        a = PageAction(type=ActionType.TYPE, selector="input#name", text="Alice")
        assert a.text == "Alice"

    def test_scroll_default_amount(self):
        a = PageAction(type=ActionType.SCROLL, direction="down")
        assert a.amount == 500

    def test_scroll_custom_amount(self):
        a = PageAction(type=ActionType.SCROLL, direction="up", amount=1000)
        assert a.amount == 1000

    def test_wait_valid(self):
        a = PageAction(type=ActionType.WAIT, amount=2000)
        assert a.amount == 2000

    def test_screenshot_no_fields_needed(self):
        a = PageAction(type=ActionType.SCREENSHOT)
        assert a.type == ActionType.SCREENSHOT

    def test_execute_js_valid(self):
        a = PageAction(type=ActionType.EXECUTE_JS, text="return document.title")
        assert a.text == "return document.title"


class TestScrapeRequestActions:
    def test_actions_field_optional(self):
        req = ScrapeRequest(url="https://example.com")
        assert req.actions is None

    def test_actions_field_accepts_list(self):
        req = ScrapeRequest(
            url="https://example.com",
            actions=[
                {"type": "click", "selector": "button"},
                {"type": "wait", "amount": 1000},
            ],
        )
        assert len(req.actions) == 2
        assert req.actions[0].type == ActionType.CLICK


class TestExecuteActions:
    @pytest.fixture
    def mock_page(self):
        return AsyncMock()

    async def test_click_action(self, mock_page, monkeypatch):
        monkeypatch.setattr(fetcher.settings, "humanize_interactions", False)
        actions = [PageAction(type=ActionType.CLICK, selector="button#go")]
        warnings = await run_actions(mock_page, actions, 30000)
        mock_page.click.assert_awaited_once()
        assert warnings == []

    async def test_type_action(self, mock_page, monkeypatch):
        monkeypatch.setattr(fetcher.settings, "humanize_interactions", False)
        actions = [PageAction(type=ActionType.TYPE, selector="input", text="hello")]
        _warnings = await run_actions(mock_page, actions, 30000)
        mock_page.fill.assert_awaited_once_with("input", "hello", timeout=15000)

    async def test_click_action_humanized(self, monkeypatch):
        monkeypatch.setattr(fetcher.settings, "humanize_interactions", True)
        page = AsyncMock()

        locator = MagicMock()
        locator.first.scroll_into_view_if_needed = AsyncMock()
        locator.first.bounding_box = AsyncMock(return_value={"x": 10, "y": 20, "width": 40, "height": 10})
        page.locator = MagicMock(return_value=locator)
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock()
        page.mouse.down = AsyncMock()
        page.mouse.up = AsyncMock()
        page.mouse.click = AsyncMock()
        actions = [PageAction(type=ActionType.CLICK, selector="button#go")]
        warnings = await run_actions(page, actions, 30000)
        assert warnings == []

        locator.first.scroll_into_view_if_needed.assert_awaited_once()
        assert page.mouse.down.await_count == 1
        assert page.mouse.up.await_count == 1

    async def test_type_action_humanized(self, monkeypatch):
        monkeypatch.setattr(fetcher.settings, "humanize_interactions", True)
        page = AsyncMock()
        page.click = AsyncMock()
        page.keyboard = MagicMock()
        page.keyboard.type = AsyncMock()
        page.keyboard.press = AsyncMock()
        actions = [PageAction(type=ActionType.TYPE, selector="input", text="hi")]
        await run_actions(page, actions, 30000)
        typed = "".join(c.args[0] for c in page.keyboard.type.await_args_list if c.args)
        assert "h" in typed and "i" in typed

    async def test_type_into_missing_field_warns(self, monkeypatch):
        monkeypatch.setattr(fetcher.settings, "humanize_interactions", True)
        page = AsyncMock()
        page.fill.side_effect = page.click.side_effect = Exception("no such element")
        warnings = await run_actions(page, [PageAction(type=ActionType.TYPE, selector="#nope", text="hi")], 30000)
        assert len(warnings) == 1
        page.keyboard.type.assert_not_called()

    async def test_execute_js_with_return(self, mock_page):
        mock_page.evaluate.side_effect = [Exception("SyntaxError: Illegal return statement"), 1]
        assert await run_actions(mock_page, [PageAction(type=ActionType.EXECUTE_JS, text="return 1")], 30000) == []
        assert "async () => { return 1" in mock_page.evaluate.await_args.args[0]

    async def test_scroll_down(self, mock_page):
        actions = [PageAction(type=ActionType.SCROLL, direction="down", amount=300)]
        await run_actions(mock_page, actions, 30000)
        mock_page.evaluate.assert_awaited_once_with("window.scrollBy(0, 300)")

    async def test_scroll_up(self, mock_page):
        actions = [PageAction(type=ActionType.SCROLL, direction="up", amount=200)]
        await run_actions(mock_page, actions, 30000)
        mock_page.evaluate.assert_awaited_once_with("window.scrollBy(0, -200)")

    async def test_wait_action(self, mock_page):
        actions = [PageAction(type=ActionType.WAIT, amount=100)]
        with patch("pawgrab.engine.fetcher.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await run_actions(mock_page, actions, 30000)
            mock_sleep.assert_awaited_once_with(0.1)

    async def test_execute_js_action(self, mock_page):
        actions = [PageAction(type=ActionType.EXECUTE_JS, text="return 42")]
        await run_actions(mock_page, actions, 30000)
        mock_page.evaluate.assert_awaited_once_with("return 42")

    async def test_action_error_returns_warning(self, mock_page, monkeypatch):
        monkeypatch.setattr(fetcher.settings, "humanize_interactions", False)
        mock_page.click.side_effect = Exception("Element not found")
        actions = [PageAction(type=ActionType.CLICK, selector="missing")]
        warnings = await run_actions(mock_page, actions, 30000)
        assert len(warnings) == 1
        assert "failed" in warnings[0].lower()

    async def test_actions_force_browser_path(self):
        mock_pool = AsyncMock()
        mock_page = AsyncMock()
        mock_pool.new_isolated_page.return_value = mock_page
        mock_page.goto.return_value = MagicMock(status=200, headers={})
        mock_page.content.return_value = "<html><body>ok</body></html>"
        mock_page.url = "https://example.com"
        actions = [PageAction(type=ActionType.WAIT, amount=100)]
        with patch("pawgrab.engine.fetcher.asyncio.sleep", new_callable=AsyncMock):
            with patch("pawgrab.engine.fetcher.detect_challenge") as mock_detect:
                mock_detect.return_value = MagicMock(detected=False)
                result = await fetch_page(
                    "https://example.com",
                    browser_pool=mock_pool,
                    actions=actions,
                )
        assert result.used_browser is True

    async def test_actions_without_browser_pool_uses_curl(self):
        actions = [PageAction(type=ActionType.CLICK, selector="button")]
        with patch("pawgrab.engine.fetcher._fetch_with_curl") as mock_curl:
            mock_curl.return_value = MagicMock(
                html="<html>ok</html>",
                status_code=200,
                url="https://example.com",
                cookies={},
                resp_headers={},
                challenge=None,
                content_bytes=None,
                action_warnings=[],
            )
            with patch("pawgrab.engine.fetcher.needs_js_rendering", return_value=False):
                _result = await fetch_page(
                    "https://example.com",
                    actions=actions,
                )

        assert mock_curl.called


async def test_wait_ends_at_the_timeout_and_later_actions_are_skipped():
    page = AsyncMock()
    t0 = time.monotonic()
    warnings = await run_actions(page, [PageAction(type="wait", amount=600_000), PageAction(type="click", selector="#a"), PageAction(type="click", selector="#b")], 100)
    assert time.monotonic() - t0 < 2
    assert "cut from 600000" in warnings[0] and "Skipped 2 action(s) from action 1" in warnings[1]
    page.click.assert_not_called()


async def test_wait_within_the_timeout_is_untouched():
    assert await run_actions(AsyncMock(), [PageAction(type="wait", amount=10)], 5_000) == []
