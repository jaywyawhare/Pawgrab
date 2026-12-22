import time
from unittest.mock import AsyncMock, patch

import fitz
import pytest

from pawgrab.engine.diff import (
    _MAX_CONTENT_CACHE,
    _content_cache,
    _content_hash,
    _diff_summary,
    _pixel_diff_percentage,
    compare_content,
    compare_screenshots,
    load_content,
    settings,
    store_content,
)
from pawgrab.models.monitor import ChangeType


class TestContentHash:
    def test_deterministic(self):
        assert _content_hash("hello") == _content_hash("hello")

    def test_different_texts_differ(self):
        assert _content_hash("hello") != _content_hash("world")

    def test_returns_sha256_hex(self):
        h = _content_hash("test")
        assert len(h) == 64
        int(h, 16)


class TestDiffSummary:
    def test_identical_texts_empty(self):
        assert _diff_summary("hello", "hello") == ""

    def test_changed_text(self):
        diff = _diff_summary("line1\nline2\n", "line1\nline3\n")
        assert "-line2" in diff
        assert "+line3" in diff

    def test_max_lines_limit(self):
        old = "\n".join([f"line{i}" for i in range(100)])
        diff = _diff_summary(old, old + "\nnewline", max_lines=5)
        assert len(diff.splitlines()) <= 5


class TestCompareContent:
    def setup_method(self):
        _content_cache.clear()

    def test_first_comparison_is_added(self):
        result = compare_content("https://example.com", "some content")
        assert result.change_type == ChangeType.ADDED
        assert result.previous_hash is None

    def test_unchanged_content(self):
        url = "https://example.com/page"
        text = "static content"

        _content_cache[url] = {"hash": _content_hash(text), "word_count": 2, "text": text}

        result = compare_content(url, text)
        assert result.change_type == ChangeType.UNCHANGED
        assert result.previous_hash == result.current_hash

    def test_modified_content(self):
        url = "https://example.com/modified"
        old_text = "old content here"
        new_text = "new content here"

        _content_cache[url] = {"hash": _content_hash(old_text), "word_count": 3, "text": old_text}

        result = compare_content(url, new_text)
        assert result.change_type == ChangeType.MODIFIED
        assert result.previous_hash != result.current_hash
        assert result.diff_summary is not None

    def test_word_counts_populated(self):
        url = "https://example.com/wc"
        old_text = "one two three"
        new_text = "one two three four"

        _content_cache[url] = {"hash": _content_hash(old_text), "word_count": 3, "text": old_text}

        result = compare_content(url, new_text)
        assert result.previous_word_count == 3
        assert result.current_word_count == 4


def _redis(**behaviour):
    return patch("pawgrab.queue.manager.get_redis", new_callable=AsyncMock, **behaviour)


class TestStoreContent:
    def setup_method(self):
        _content_cache.clear()

    async def test_stores_to_in_memory_cache(self):
        url = "https://example.com/store"
        text = "content to store"
        with _redis(side_effect=Exception("no redis")):
            await store_content(url, text)

        assert url in _content_cache
        assert _content_cache[url]["hash"] == _content_hash(text)

    async def test_lru_eviction_at_max(self):
        for i in range(_MAX_CONTENT_CACHE + 5):
            with _redis(side_effect=Exception("no redis")):
                await store_content(f"https://example.com/{i}", f"content {i}")
        assert len(_content_cache) <= _MAX_CONTENT_CACHE

    async def test_stores_to_redis_when_available(self):
        mock_redis = AsyncMock()
        mock_redis.set = AsyncMock()
        with _redis(return_value=mock_redis):
            await store_content("https://example.com/redis", "redis content")
        mock_redis.set.assert_called_once()


class TestPixelDiff:
    def test_identical_images(self):
        data = bytes(range(256)) * 4
        assert _pixel_diff_percentage(data, data) == 0.0

    def test_different_sizes(self):
        assert _pixel_diff_percentage(bytes(100), bytes(1000)) == 100.0

    def test_partial_diff(self):
        img1 = bytes([0, 0, 0, 0] * 100)
        img2 = bytes([255, 255, 255, 255] * 50 + [0, 0, 0, 0] * 50)
        pct = _pixel_diff_percentage(img1, img2)
        assert 0 < pct <= 100

    def test_empty_images(self):
        assert _pixel_diff_percentage(b"", b"") == 0.0

    def test_counts_pixels_of_decoded_images_quickly(self):
        width, height = 1000, 3000
        before = bytearray(b"\x10\x20\x30" * (width * height))
        after = bytearray(before)
        after[: 3 * width * 600 : 3] = b"\x11" * (width * 600)
        first, second = (fitz.Pixmap(fitz.csRGB, width, height, bytes(data), False).tobytes("png") for data in (before, after))
        started = time.process_time()
        assert _pixel_diff_percentage(first, second) == pytest.approx(20.0)
        assert time.process_time() - started < 0.7


def test_summary_puts_every_diff_line_on_its_own_line():
    assert _diff_summary("a\nb", "a\nc").splitlines() == ["--- ", "+++ ", "@@ -1,2 +1,2 @@", " a", "-b", "+c"]


async def test_snapshot_from_another_worker_wins_over_this_process():
    import orjson

    url = "https://example.com/shared"
    _content_cache[url] = {"hash": _content_hash("stale"), "word_count": 1, "text": "stale"}
    redis = AsyncMock()
    redis.get.return_value = orjson.dumps({"hash": _content_hash("fresh"), "word_count": 1, "text": "fresh"})
    with _redis(return_value=redis):
        await load_content(url)
    assert compare_content(url, "fresh").change_type == ChangeType.UNCHANGED


async def test_change_in_a_long_page_does_not_report_its_tail_as_new():
    url = "https://example.com/long"
    text = "\n".join(f"line {i}" for i in range(60_000))
    with _redis(side_effect=Exception("no redis")):
        await store_content(url, text)
    summary = compare_content(url, text.replace("line 5\n", "LINE 5\n")).diff_summary
    assert "+LINE 5" in summary
    assert summary.count("@@") == 2


def _png(width, height, rows_changed=0):
    data = bytearray(b"\x10\x20\x30" * (width * height))
    data[: 3 * width * rows_changed] = b"\xff" * (3 * width * rows_changed)
    return fitz.Pixmap(fitz.csRGB, width, height, bytes(data), False).tobytes("png")


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (_png(100, 200), _png(100, 250), 20.0),
        (_png(100, 250), _png(100, 200, 50), 40.0),
        (_png(100, 100), _png(200, 100), 50.0),
        (_png(100, 100), _png(100, 100), 0.0),
    ],
)
def test_only_the_area_outside_the_overlap_counts_as_changed(before, after, expected):
    assert _pixel_diff_percentage(before, after) == pytest.approx(expected)


@pytest.mark.parametrize(("ttl", "default", "expected"), [(None, 60, 60), (None, 0, None), (0, 60, None), (5, 60, 5)])
async def test_zero_ttl_means_no_expiry(monkeypatch, ttl, default, expected):
    monkeypatch.setattr(settings, "monitor_ttl", default)
    redis = AsyncMock()
    redis.get = AsyncMock(return_value=None)
    with _redis(return_value=redis):
        await store_content("https://example.com/ttl", "x", ttl=ttl)
        await compare_screenshots("https://example.com/ttl", b"x", ttl=ttl)
    assert [call.kwargs["ex"] for call in redis.set.await_args_list] == [expected, expected]
