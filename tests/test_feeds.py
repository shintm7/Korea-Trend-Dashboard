import csv
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from helpers import rss  # noqa: E402
from radar.extract import Rules  # noqa: E402
from radar.feeds import Feed, HttpFetcher, RobotsCache, parse_feed_bytes  # noqa: E402
from radar.pipeline import finalize_days, run_once  # noqa: E402
from radar.state import new_state  # noqa: E402
from radar.util import load_settings  # noqa: E402

NOW = time.time()


class ParseTests(unittest.TestCase):
    def items(self, n=5):
        return [(f"테스트 기사 제목 {i}", NOW - i * 600) for i in range(n)]

    def test_normal(self):
        r = parse_feed_bytes("f", rss(self.items()), NOW, 24)
        self.assertEqual(r.status, "ok")
        self.assertEqual(len(r.items), 5)
        self.assertFalse(r.stale)

    def test_truncated_xml_still_reads_items(self):
        full = rss(self.items(8))
        r = parse_feed_bytes("f", full[: int(len(full) * 0.6)], NOW, 24)
        self.assertEqual(r.status, "ok")
        self.assertGreaterEqual(len(r.items), 2)

    def test_dc_date_only(self):
        r = parse_feed_bytes("f", rss(self.items(), dc_date=True), NOW, 24)
        self.assertEqual(r.status, "ok")
        self.assertTrue(all(i.ts for i in r.items))

    def test_euc_kr(self):
        r = parse_feed_bytes("f", rss([("한글 제목 확인", NOW)], encoding="euc-kr"), NOW, 24)
        self.assertEqual(r.items[0].title, "한글 제목 확인")

    def test_html_block_page_is_parse_error(self):
        r = parse_feed_bytes("f", "<html><body>Access Denied</body></html>".encode(), NOW, 24)
        self.assertIn(r.status, ("parse_error", "empty"))
        self.assertFalse(r.ok)

    def test_stale_feed_flagged(self):
        r = parse_feed_bytes("f", rss([("옛 기사", NOW - 30 * 3600)]), NOW, 24)
        self.assertEqual(r.status, "ok")
        self.assertTrue(r.stale)


    def test_naive_kst_stamps_read_as_utc_are_shifted_back(self):
        # 한국 시각을 시간대 없이 적은 피드: 실제로는 방금~2시간 전인 기사가 UTC로 읽혀 7~9시간 미래로 보인다
        items = [(f"기사 {i}", NOW + 9 * 3600 - i * 1800) for i in range(6)]
        r = parse_feed_bytes("f", rss(items), NOW, 24)
        self.assertLessEqual(max(i.ts for i in r.items), NOW + 5)
        self.assertFalse(r.stale)

    def test_single_future_item_is_not_shifted(self):
        items = [("예약 기사", NOW + 3 * 3600)] + [(f"기사 {i}", NOW - i * 3600) for i in range(1, 8)]
        r = parse_feed_bytes("f", rss(items), NOW, 24)
        self.assertGreater(max(i.ts for i in r.items), NOW + 3600)


    def test_naive_kst_flag_shifts_even_a_slow_feed(self):
        # 기사가 드문 분야 피드: 마지막 기사 1건만 최근이라 자동 보정(25% 규칙)이 걸리지 않는다
        items = [("방금 기사", NOW + 9 * 3600 - 1800)] + [(f"옛 기사 {i}", NOW + 9 * 3600 - (i + 1) * 20 * 3600)
                                                             for i in range(1, 9)]
        auto = parse_feed_bytes("f", rss(items), NOW, 24)
        self.assertGreater(max(i.ts for i in auto.items), NOW + 3600)          # 표시 없이는 미래로 남는다 (기존 한계)
        flagged = parse_feed_bytes("f", rss(items), NOW, 24, naive_kst=True)
        self.assertAlmostEqual(max(i.ts for i in flagged.items), NOW - 1800, delta=2)
        self.assertFalse(flagged.stale)

    def test_naive_kst_flag_does_not_shift_twice(self):
        items = [(f"기사 {i}", NOW + 9 * 3600 - i * 1800) for i in range(6)]    # 자동 보정 조건도 만족
        r = parse_feed_bytes("f", rss(items), NOW, 24, naive_kst=True)
        self.assertAlmostEqual(max(i.ts for i in r.items), NOW, delta=2)       # 9시간만 되돌림 (18시간 아님)


class RobotsCacheTests(unittest.TestCase):
    def _feed(self, fid="f-eco", url="https://example.com/rss.xml"):
        return Feed(fid, "f", "F", "economy", "경제", url)

    def test_timeout_connection_and_request_exception_retry_and_reason(self):
        cases = [
            (requests.ConnectTimeout("secret-internal-timeout"), "Timeout"),
            (requests.ReadTimeout("read timed out"), "Timeout"),
            (requests.ConnectionError("remote closed https://secret"), "ConnectionError"),
            (requests.TooManyRedirects("too many redirects"), "RequestException"),
        ]
        for exc, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason, exc=type(exc).__name__):
                calls = []

                class MockSession:
                    def get(self, url, **kw):
                        calls.append(url)
                        raise exc

                cache = RobotsCache(MockSession(), "RadarBot", 10.0)
                with patch("radar.feeds.time.sleep") as mock_sleep:
                    verdict, reason = cache.check_with_reason("https://example.com/a.xml")
                    self.assertEqual((verdict, reason), ("unavailable", expected_reason))
                    self.assertEqual(len(calls), 2)
                    mock_sleep.assert_called_once_with(1.0)
                    # 동일 호스트 캐시 히트 시 추가 요청 없음 + 원인 유지
                    self.assertEqual(cache.check_with_reason("https://example.com/b.xml"), ("unavailable", expected_reason))
                    self.assertEqual(len(calls), 2)

                # HttpFetcher 전달 시 짧은 사유만 포함 (예외 상세 문자열 미노출)
                fetcher = HttpFetcher(load_settings())
                with patch.object(fetcher.session, "get", side_effect=exc), patch("radar.feeds.time.sleep"):
                    res = fetcher.fetch(self._feed(), now=NOW)
                self.assertEqual(res.status, "robots_unavailable")
                self.assertEqual(res.error, f"robots.txt를 확인하지 못함 ({expected_reason})")

    def test_http_5xx_retries_with_1s_backoff_and_preserves_code(self):
        calls = []

        class Resp503:
            status_code = 503
            text = "Service Unavailable"
            headers = {}

        class MockSession:
            def get(self, url, **kw):
                calls.append(url)
                return Resp503()

        cache = RobotsCache(MockSession(), "RadarBot", 10.0)
        with patch("radar.feeds.time.sleep") as mock_sleep:
            self.assertEqual(cache.check_with_reason("https://example.com/rss"), ("unavailable", "HTTP 503"))
            self.assertEqual(len(calls), 2)
            mock_sleep.assert_called_once_with(1.0)

    def test_http_429_preserves_retry_behavior_and_reason(self):
        calls = []

        class Resp429:
            status_code = 429
            text = "Too Many Requests"
            headers = {}

        class MockSession:
            def get(self, url, **kw):
                calls.append(url)
                return Resp429()

        cache = RobotsCache(MockSession(), "RadarBot", 10.0)
        with patch("radar.feeds.time.sleep") as mock_sleep:
            self.assertEqual(cache.check_with_reason("https://example.com/rss"), ("unavailable", "HTTP 429"))
            self.assertEqual(len(calls), 2)
            mock_sleep.assert_called_once_with(1.0)

        # Retry-After > 2.0s 인 경우 재시도 없이 즉시 unavailable + HTTP 429 캐시
        calls2 = []

        class Resp429RetryAfter:
            status_code = 429
            headers = {"Retry-After": "30"}

        class MockSession2:
            def get(self, url, **kw):
                calls2.append(url)
                return Resp429RetryAfter()

        cache2 = RobotsCache(MockSession2(), "RadarBot", 10.0)
        with patch("radar.feeds.time.sleep") as mock_sleep2:
            self.assertEqual(cache2.check_with_reason("https://example.com/rss"), ("unavailable", "HTTP 429"))
            self.assertEqual(len(calls2), 1)
            mock_sleep2.assert_not_called()

    def test_retry_recovery_after_transient_error(self):
        for fail_exc in (requests.Timeout("t"), requests.ConnectionError("c"), None):
            with self.subTest(fail_exc=fail_exc):
                calls = []

                class OkResp:
                    status_code = 200
                    text = "User-agent: *\nAllow: /\n"
                    headers = {}

                class Err502:
                    status_code = 502
                    text = "Bad Gateway"
                    headers = {}

                class MockSession:
                    def get(self, url, **kw):
                        calls.append(url)
                        if len(calls) == 1:
                            if fail_exc is not None:
                                raise fail_exc
                            return Err502()
                        return OkResp()

                cache = RobotsCache(MockSession(), "RadarBot", 10.0)
                with patch("radar.feeds.time.sleep") as mock_sleep:
                    self.assertEqual(cache.check_with_reason("https://example.com/rss"), ("allowed", ""))
                    self.assertEqual(cache.check("https://example.com/rss"), "allowed")
                    self.assertEqual(len(calls), 2)
                    mock_sleep.assert_called_once_with(1.0)

    def test_pipeline_and_health_csv_schema_compatibility(self):
        cfg = load_settings()
        fetcher = HttpFetcher(cfg)

        class Err503:
            status_code = 503
            text = "Service Unavailable"
            headers = {}

        state = new_state()
        rules = Rules.from_lists([], [])
        feed = self._feed("etnews-candidate", "https://rss.etnews.com/Section901.xml")
        with patch.object(fetcher.session, "get", return_value=Err503()), patch("radar.feeds.time.sleep"):
            summary = run_once(cfg, [feed], fetcher, state, NOW, rules, log=lambda *_: None)

        self.assertEqual(summary["statuses"], {"robots_unavailable": 1})
        self.assertEqual(summary["feeds_expected"], 1)
        self.assertEqual(summary["feeds_ok"], 0)

        tmp = Path(tempfile.mkdtemp())
        finalize_days(cfg, state, NOW + 3 * 86400, tmp, log=lambda *_: None)
        day_str = time.strftime("%Y-%m-%d", time.gmtime(NOW + 9 * 3600))
        health_path = tmp / "health" / f"{day_str}.csv"
        with open(health_path, encoding="utf-8", newline="") as f:
            rd = csv.DictReader(f)
            self.assertEqual(
                rd.fieldnames,
                ["feed_id", "runs", "ok_runs", "stale_runs", "items_new", "last_status", "last_error"],
            )
            rows = list(rd)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["last_status"], "robots_unavailable")
        self.assertEqual(rows[0]["last_error"], "robots.txt를 확인하지 못함 (HTTP 503)")


if __name__ == "__main__":
    unittest.main()
