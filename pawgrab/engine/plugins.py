from __future__ import annotations

import importlib
import inspect
from typing import Any

import structlog

from pawgrab.config import settings
from pawgrab.engine.hooks import VALID_HOOKS

logger = structlog.get_logger()


class PluginManager:
    def __init__(self):
        self._plugins: dict[str, Any] = {}

    def register_plugin(self, name: str, plugin: Any) -> None:
        self._plugins[name] = plugin
        logger.info("plugin_registered", name=name, hooks=sorted(h for h in VALID_HOOKS if callable(getattr(plugin, h, None))))

    def load_plugin(self, module_path: str) -> bool:
        """Load the Plugin class of a Python module; False if that fails."""
        try:
            plugin = importlib.import_module(module_path).Plugin()
            self.register_plugin(getattr(plugin, "name", module_path), plugin)
            return True
        except Exception as exc:
            logger.error("plugin_load_failed", module=module_path, error=str(exc))
            return False

    async def fire(self, event: str, **kwargs: Any) -> bool:
        """Call an event on each plugin in load order; False if one of them failed."""
        ok = True
        for name, plugin in list(self._plugins.items()):
            handler = getattr(plugin, event, None)
            if not callable(handler):
                continue
            try:
                out = handler(**kwargs)
                if inspect.isawaitable(out):
                    await out
            except Exception as exc:
                ok = False
                logger.warning("plugin_failed", name=name, hook=event, error=str(exc))
        return ok

    @property
    def names(self) -> list[str]:
        return list(self._plugins)

    @property
    def cacheable(self) -> bool:
        """Whether every plugin allows its results to be served from the cache."""
        return all(getattr(p, "cacheable", True) for p in self._plugins.values())


plugin_manager = PluginManager()


def load_plugins_from_config() -> None:
    """Load the plugins listed in PAWGRAB_PLUGINS."""
    for module_path in settings.plugins.split(","):
        if module_path.strip():
            plugin_manager.load_plugin(module_path.strip())
