from __future__ import annotations

import asyncio
import time

import structlog

from pawgrab.config import settings
from pawgrab.engine.humanize import human_click, human_type
from pawgrab.models.scrape import ActionType

logger = structlog.get_logger()


async def _evaluate_js(page, script: str):
    """Run user JavaScript, wrapped in a function when it uses ``return`` or ``await``."""
    try:
        return await page.evaluate(script)
    except Exception as exc:
        if not any(m in str(exc) for m in ("Illegal return", "reserved word", "await is only valid")):
            raise
    return await page.evaluate(f"(async () => {{ {script}\n }})()")


async def run_actions(page: object, actions: list, timeout: int) -> list[str]:
    """Execute page actions in order.
    @param timeout int - milliseconds for the whole list; actions after the deadline are skipped
    @return list[str] - warnings
    """
    warnings: list[str] = []
    deadline = time.monotonic() + timeout / 1000
    share = max(timeout // (len(actions) + 1), 5_000)
    humanize = settings.humanize_interactions
    for i, action in enumerate(actions):
        left = int((deadline - time.monotonic()) * 1000)
        if left <= 0:
            warnings.append(f"Skipped {len(actions) - i} action(s) from action {i} ({action.type.value}): the {timeout} ms timeout was reached")
            break
        per_action_timeout = min(share, left)
        try:
            match action.type:
                case ActionType.CLICK:
                    box = None
                    if humanize:
                        target = page.locator(action.selector).first
                        await target.scroll_into_view_if_needed(timeout=per_action_timeout)
                        box = await target.bounding_box(timeout=per_action_timeout)
                    if box:
                        await human_click(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    else:
                        await page.click(action.selector, timeout=per_action_timeout)
                case ActionType.TYPE:
                    if humanize:
                        await human_type(page, action.selector, action.text, timeout=per_action_timeout)
                    else:
                        await page.fill(action.selector, action.text, timeout=per_action_timeout)
                case ActionType.SCROLL:
                    direction = -1 if action.direction == "up" else 1
                    px = (action.amount or 500) * direction
                    await page.evaluate(f"window.scrollBy(0, {px})")
                case ActionType.WAIT:
                    amount = action.amount or 0
                    await asyncio.sleep(min(amount, left) / 1000)
                    if amount > left:
                        warnings.append(f"Action {i} (wait): cut from {amount} to {left} ms by the timeout")
                case ActionType.WAIT_FOR:
                    await page.wait_for_selector(action.selector, timeout=per_action_timeout)
                case ActionType.SCREENSHOT:
                    warnings.append(f"Action {i} (screenshot): use the top-level screenshot=true option; standalone screenshot actions are not returned")
                case ActionType.EXECUTE_JS:
                    await asyncio.wait_for(
                        _evaluate_js(page, action.text),
                        timeout=per_action_timeout / 1000,
                    )
                case ActionType.SELECT:
                    await page.select_option(action.selector, action.text, timeout=per_action_timeout)
                case ActionType.CHECK:
                    await page.check(action.selector, timeout=per_action_timeout)
                case ActionType.UNCHECK:
                    await page.uncheck(action.selector, timeout=per_action_timeout)
                case ActionType.FOCUS:
                    await page.focus(action.selector, timeout=per_action_timeout)
                case ActionType.HOVER:
                    await page.hover(action.selector, timeout=per_action_timeout)
                case ActionType.FILL_FORM:
                    for field_selector, value in (action.form_data or {}).items():
                        await page.fill(field_selector, value, timeout=per_action_timeout)
                case ActionType.SUBMIT_FORM:
                    form = page.locator(action.selector)
                    submit_btn = form.locator('[type="submit"], button[type="submit"], input[type="submit"]')
                    if await submit_btn.count() > 0:
                        await submit_btn.first.click(timeout=per_action_timeout)
                    else:
                        await page.evaluate("(sel) => document.querySelector(sel).submit()", action.selector)
                case ActionType.PRESS_KEY:
                    if action.selector:
                        await page.press(action.selector, action.text, timeout=per_action_timeout)
                    else:
                        await page.keyboard.press(action.text)
        except Exception as exc:
            logger.warning("action_failed", action=action.type.value, index=i, error=str(exc))
            warnings.append(f"Action {i} ({action.type.value}) failed: {exc}")
    return warnings
