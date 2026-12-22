import threading

import pytest

from pawgrab.engine.metrics import Metrics, _Counter, _Histogram


class TestCounter:
    def test_counter_operations(self):
        c = _Counter()
        assert c.value == 0
        c.inc()
        assert c.value == 1
        c.inc(5)
        assert c.value == 6
        c.inc(3)
        c.inc(7)
        assert c.value == 16

    def test_thread_safe_concurrent_increments(self):
        c = _Counter()

        def worker():
            for _ in range(1000):
                c.inc()

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert c.value == 10_000


class TestHistogram:
    def test_initial_state(self):
        h = _Histogram()
        assert h.count == 0
        assert h.sum == 0.0

    def test_observe(self):
        h = _Histogram()
        h.observe(1.0)
        h.observe(2.0)
        assert h.count == 2
        assert h.sum == 3.0

    def test_snapshot_has_inf_bucket(self):
        h = _Histogram()
        h.observe(0.1)
        snap = h.snapshot()
        assert "buckets" in snap
        assert snap["buckets"]["+Inf"] == 1

    def test_bucket_cumulative_counts(self):
        h = _Histogram(buckets=(0.5, 1.0, 2.0))
        h.observe(0.3)
        h.observe(0.8)
        h.observe(1.5)
        snap = h.snapshot()
        assert snap["buckets"]["0.5"] == 1
        assert snap["buckets"]["1.0"] == 2
        assert snap["buckets"]["2.0"] == 3
        assert snap["buckets"]["+Inf"] == 3

    def test_snapshot_sum_rounded(self):
        h = _Histogram()
        h.observe(1.0 / 3)
        snap = h.snapshot()
        assert len(str(snap["sum"])) < 10


class TestMetrics:
    @pytest.fixture
    def m(self):
        return Metrics()

    def test_initial_counters_zero(self, m):
        assert m.scrape_total.value == 0
        assert m.extract_total.value == 0
        assert m.crawl_total.value == 0

    def test_to_prometheus_format(self, m):
        m.scrape_total.inc(3)
        output = m.to_prometheus()
        assert "pawgrab_scrape_total 3" in output
        assert "# TYPE pawgrab_scrape_total counter" in output
        assert "pawgrab_request_duration_seconds" in output
        assert '_bucket{le="' in output
        assert output.endswith("\n")

    def test_to_dict_structure(self, m):
        m.scrape_total.inc(5)
        m.scrape_success.inc(4)
        d = m.to_dict()
        assert d["scrape"]["total"] == 5
        assert d["scrape"]["success"] == 4
        assert "request_duration" in d

    def test_to_dict_histogram_snapshot(self, m):
        m.scrape_duration.observe(1.5)
        d = m.to_dict()
        assert d["scrape_duration"]["count"] == 1
        assert d["scrape_duration"]["sum"] == 1.5


class TestSharedTotals:
    async def test_worker_counts_reach_the_api_process(self, fake_redis):
        api, worker = Metrics(), Metrics()
        worker.scrape_total.inc(3)
        worker.scrape_duration.observe(0.2)
        await worker.sync()
        api.scrape_total.inc()
        await api.sync()
        api.scrape_total.inc()
        assert api.to_dict()["scrape"]["total"] == 5
        assert api.to_dict()["scrape_duration"]["buckets"]["0.25"] == 1
        assert "pawgrab_scrape_total 5\n" in api.to_prometheus()

    async def test_counts_are_sent_once(self, fake_redis):
        m = Metrics()
        m.crawl_pages.inc(2)
        await m.sync()
        await m.sync()
        assert m.to_dict()["crawl"]["pages"] == 2

    async def test_redis_outage_keeps_and_later_sends_the_counts(self, fake_redis, monkeypatch):
        m = Metrics()
        m.batch_total.inc()
        with monkeypatch.context() as down:
            down.setattr("pawgrab.queue.manager.get_redis", lambda: (_ for _ in ()).throw(ConnectionError("down")))
            with pytest.raises(ConnectionError):
                await m.sync()
        assert m.to_dict()["batch"]["total"] == 1
        await m.sync()
        assert Metrics().to_dict()["batch"]["total"] == 0
        other = Metrics()
        await other.sync()
        assert other.to_dict()["batch"]["total"] == 1
