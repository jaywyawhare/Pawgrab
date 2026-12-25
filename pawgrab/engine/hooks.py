from __future__ import annotations

from typing import Any

VALID_HOOKS = frozenset(
    {
        "before_fetch",
        "after_fetch",
        "before_extract",
        "after_extract",
        "on_error",
    }
)


class ResultCapture:
    def __init__(self):
        self.result = None

    async def fire(self, event: str, **kwargs: Any) -> None:
        """Keep the page that the last fetch returned."""
        if event == "after_fetch":
            self.result = kwargs["result"]
