import os
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from pawgrab.config import Settings


@pytest.mark.parametrize(
    "attr,expected",
    [
        ("host", "0.0.0.0"),
        ("port", 8000),
        ("log_level", "info"),
        ("redis_url", "redis://localhost:6379/0"),
        ("rate_limit_rpm", 60),
        ("browser_pool_size", 5),
        ("proxy_rotation_policy", "round_robin"),
        ("search_provider", "duckduckgo"),
        ("respect_robots", True),
        ("stealth_mode", True),
        ("llm_provider", "openai"),
        ("storage_backend", ""),
        ("cache_ttl", 0),
    ],
)
def test_defaults(attr, expected):
    assert getattr(Settings(_env_file=None), attr) == expected


@pytest.mark.parametrize(
    "env_var,attr,value,expected",
    [
        ("PAWGRAB_PORT", "port", "9000", 9000),
        ("PAWGRAB_API_KEY", "api_key", "secret123", "secret123"),
        ("PAWGRAB_REDIS_URL", "redis_url", "redis://myhost:6379/1", "redis://myhost:6379/1"),
        ("PAWGRAB_OPENAI_API_KEY", "openai_api_key", "sk-test123", "sk-test123"),
        ("PAWGRAB_RATE_LIMIT_RPM", "rate_limit_rpm", "120", 120),
        ("PAWGRAB_BROWSER_POOL_SIZE", "browser_pool_size", "10", 10),
        ("PAWGRAB_PROXY_ROTATION_POLICY", "proxy_rotation_policy", "random", "random"),
        ("PAWGRAB_SEARCH_PROVIDER", "search_provider", "bing", "bing"),
        ("PAWGRAB_STORAGE_BACKEND", "storage_backend", "filesystem", "filesystem"),
    ],
)
def test_env_overrides(env_var, attr, value, expected):
    with patch.dict(os.environ, {env_var: value}):
        assert getattr(Settings(), attr) == expected


@pytest.mark.parametrize(
    "env_var,value",
    [
        ("PAWGRAB_PORT", "0"),
        ("PAWGRAB_PORT", "70000"),
        ("PAWGRAB_BROWSER_POOL_SIZE", "0"),
        ("PAWGRAB_BROWSER_POOL_SIZE", "21"),
        ("PAWGRAB_RATE_LIMIT_RPM", "0"),
        ("PAWGRAB_MEMORY_THRESHOLD_PERCENT", "101"),
    ],
)
def test_invalid_values_raise(env_var, value):
    from pydantic import ValidationError

    with patch.dict(os.environ, {env_var: value}):
        with pytest.raises(ValidationError):
            Settings()


def test_dotenv_is_read_and_real_environment_wins(tmp_path, monkeypatch):
    """`pawgrab init` and the quickstart both write a .env for `pawgrab serve` to use."""
    (tmp_path / ".env").write_text("PAWGRAB_API_KEY=from-file\nPAWGRAB_PORT=9001\nPAWGRAB_REMOVED_OPTION=1\nOTHER=x\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PAWGRAB_PORT", "9002")
    loaded = Settings()
    assert (loaded.api_key, loaded.port) == ("from-file", 9002)


def test_env_example_matches_the_settings(monkeypatch):
    """Every option is listed, none is stale, and the values shown are the real defaults."""

    example = Path(__file__).parent.parent / ".env.example"
    names = {n.removeprefix("PAWGRAB_").lower() for n in re.findall(r"^#? ?(PAWGRAB_\w+)=", example.read_text(), re.M)}
    assert names == set(Settings.model_fields)
    for name in list(os.environ):
        if name.startswith("PAWGRAB_"):
            monkeypatch.delenv(name)
    assert Settings(_env_file=example).model_dump() == Settings(_env_file=None).model_dump()


def test_every_setting_is_documented():
    doc = (Path(__file__).parent.parent / "docs" / "configuration.md").read_text()
    documented = {n for n in re.findall(r"PAWGRAB_([A-Z0-9_]+)`", doc)}
    assert documented == {n.upper() for n in Settings.model_fields}
