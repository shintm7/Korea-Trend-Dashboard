"""수집 공백(max_gap_h) 계산과 gap_long / gap_unknown 판정."""
import csv
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from helpers import write_feed  # noqa: E402
from radar import quality  # noqa: E402
from radar.extract import Rules  # noqa: E402
from radar.feeds import Feed, FixtureFetcher  # noqa: E402
from radar.pipeline import finalize_days, run_once  # noqa: E402
from radar.state import new_state  # noqa: E402
from radar.util import load_settings, read_wordlist  # noqa: E402

CFG = load_settings()
RULES = Rules.from_lists(read_wordlist(ROOT / "config/stopwords.txt"), read_wordlist(ROOT / "config/politics_terms.txt"))
FEEDS = [Feed("a-eco", "a", "A", "economy", "경제", "u1")]


def at(day, hhmm):
    import datetime as dt
    h, m = hhmm.split(":")
    return dt.datetime.fromisoformat(f"{day}T{h}:{m}:00+09:00").timestamp()


class MaxGapTests(unittest.TestCase):
    def test_regular_hourly(self):
        ts = [at("2026-11-01", "23:30")] + [at("2026-11-02", f"{h:02d}:30") for h in range(24)] + [at("2026-11-03", "00:30")]
        self.assertAlmostEqual(quality.max_gap_hours(ts, "2026-11-02"), 1.0, places=2)

    def test_long_gap_inside_the_day(self):
        ts = [at("2026-11-01", "23:00"), at("2026-11-02", "01:00"), at("2026-11-02", "08:00"), at("2026-11-02", "09:00"),
              at("2026-11-02", "23:00"), at("2026-11-03", "00:30")]
        self.assertAlmostEqual(quality.max_gap_hours(ts, "2026-11-02"), 14.0, places=2)   # 09:00 → 23:00

    def test_gap_across_midnight_counts_for_both_days(self):
        # 11/1 21:00 에 한 번 돌고 11/2 04:00 에 다시 돎 → 7시간 공백이 두 날 모두에 걸친다
        ts = ([at("2026-10-31", "23:30")] + [at("2026-11-01", f"{h:02d}:00") for h in range(0, 22)] +
              [at("2026-11-02", "04:00")] + [at("2026-11-02", f"{h:02d}:30") for h in range(5, 24)] + [at("2026-11-03", "00:30")])
        self.assertAlmostEqual(quality.max_gap_hours(ts, "2026-11-01"), 7.0, places=2)
        self.assertAlmostEqual(quality.max_gap_hours(ts, "2026-11-02"), 7.0, places=2)

    def test_no_earlier_run_counts_from_midnight(self):
        ts = [at("2026-11-02", "08:00"), at("2026-11-02", "09:00"), at("2026-11-03", "00:10")]
        self.assertAlmostEqual(quality.max_gap_hours(ts, "2026-11-02"), 15 + 10 / 60, places=2)   # 09:00 → 다음 날 00:10
        self.assertAlmostEqual(quality.max_gap_hours([at("2026-11-02", "08:00"), at("2026-11-02", "09:00"),
                                                       at("2026-11-02", "10:00"), at("2026-11-03", "00:10")],
                                                      "2026-11-02"), 14 + 10 / 60, places=2)

    def test_no_runs_at_all_is_a_full_day_gap(self):
        self.assertAlmostEqual(quality.max_gap_hours([], "2026-11-02"), 24.0, places=2)


class FlagTests(unittest.TestCase):
    base = {"date": "2026-11-02", "stories": 100, "runs": 12, "coverage": 1.0, "reset": False}

    def test_gap_long_only_above_threshold(self):
        self.assertEqual(quality.evaluate_day({**self.base, "max_gap_h": 6.0}, [], CFG), [])
        self.assertEqual(quality.evaluate_day({**self.base, "max_gap_h": 6.1}, [], CFG), ["gap_long"])

    def test_gap_unknown_when_recording_started_late(self):
        self.assertEqual(quality.evaluate_day({**self.base, "max_gap_h": ""}, [], CFG), ["gap_unknown"])

    def test_old_meta_without_the_field_is_unaffected(self):
        self.assertEqual(quality.evaluate_day(dict(self.base), [], CFG), [])


class PipelineGapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.fx, self.data = self.tmp / "fx", self.tmp / "data"
        self.fetcher = FixtureFetcher(self.fx, CFG)
        self.state = new_state()

    def run_at(self, day, hhmm):
        now = at(day, hhmm)
        write_feed(self.fx, "a-eco", [("편의점 디저트 신상 출시", now - 600)])
        return run_once(CFG, FEEDS, self.fetcher, self.state, now, RULES, log=lambda *_: None)

    def test_run_times_recorded_and_pruned_after_five_days(self):
        self.run_at("2026-11-01", "10:00")
        self.run_at("2026-11-01", "12:00")
        self.assertEqual(self.state["meta"]["run_ts_start"], at("2026-11-01", "10:00"))
        self.assertEqual(len(self.state["meta"]["run_ts"]), 2)
        self.run_at("2026-11-08", "10:00")                       # 5일을 넘긴 기록은 버린다. 시작 시각은 유지
        self.assertEqual(self.state["meta"]["run_ts"], [at("2026-11-08", "10:00")])
        self.assertEqual(self.state["meta"]["run_ts_start"], at("2026-11-01", "10:00"))

    def test_finalized_day_gets_gap_or_unknown(self):
        for hh in ("22:30",):
            self.run_at("2026-11-01", hh)                         # 기록 시작 (11/1 은 0시부터 알 수 없음)
        for hh in ("01:30", "09:30", "10:30", "20:30"):
            self.run_at("2026-11-02", hh)                         # 10:30 → 20:30 = 10시간 공백
        self.run_at("2026-11-03", "00:30")
        finalize_days(CFG, self.state, at("2026-11-04", "01:00"), self.data, log=lambda *_: None)
        days = {d["date"]: d for d in quality.read_days(self.data / "days.csv")}
        self.assertEqual(days["2026-11-01"]["max_gap_h"], "")                 # 기록 시작 전의 날 → 알 수 없음
        self.assertIn("gap_unknown", days["2026-11-01"]["flags"])
        self.assertEqual(days["2026-11-02"]["max_gap_h"], "10.0")
        self.assertIn("gap_long", days["2026-11-02"]["flags"])
        self.assertEqual(days["2026-11-02"]["incomplete"], "1")


class SuccessOnlyRunTsGapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.fx, self.data = self.tmp / "fx", self.tmp / "data"
        self.fx.mkdir(parents=True, exist_ok=True)
        self.fetcher = FixtureFetcher(self.fx, CFG)
        self.state = new_state()
        self.feeds = [
            Feed("a-eco", "a", "A", "economy", "A 경제", "u1"),
            Feed("b-eco", "b", "B", "economy", "B 경제", "u2"),
        ]

    def _clear_fixtures(self):
        for p in self.fx.iterdir():
            p.unlink()

    def _seed_history(self, stories=48):
        hist = [
            {
                "date": f"2026-10-{20 + i:02d}",
                "stories": stories,
                "politics_dropped": 0,
                "keywords_stored": 10,
                "keywords_below_min": 0,
                "runs": 24,
                "expected_feeds": 2,
                "coverage": 1.0,
                "stale_feed_runs": 0,
                "max_gap_h": 1.0,
                "incomplete": 0,
                "flags": "",
            }
            for i in range(7)
        ]
        quality.write_days(self.data / "days.csv", hist)

    def _run_ok(self, day: str, hhmm: str, unique_prefix: str | None = None):
        self._clear_fixtures()
        now = at(day, hhmm)
        tag = unique_prefix or f"{day}-{hhmm}"
        for f in self.feeds:
            write_feed(self.fx, f.id, [(f"경제 반도체 {f.id} {tag}", now - 600)])
        return run_once(CFG, self.feeds, self.fetcher, self.state, now, RULES, log=lambda *_: None)

    def _run_all_fail(self, day: str, hhmm: str):
        self._clear_fixtures()
        now = at(day, hhmm)
        for f in self.feeds:
            (self.fx / f"{f.id}.timeout").write_text("", encoding="utf-8")
        return run_once(CFG, self.feeds, self.fetcher, self.state, now, RULES, log=lambda *_: None)

    def test_consecutive_total_failure_7h_triggers_gap_long_and_preserves_health(self):
        self._seed_history(stories=34)
        self._run_ok("2026-11-01", "23:17")
        fail_hours = set(range(8, 15))  # 08:17 ~ 14:17 (7시간 연속 전체 실패 → 실제 공백 8.0시간)
        for h in range(24):
            hhmm = f"{h:02d}:17"
            if h in fail_hours:
                summary = self._run_all_fail("2026-11-02", hhmm)
                self.assertEqual(summary["feeds_ok"], 0)
            else:
                summary = self._run_ok("2026-11-02", hhmm)
                self.assertEqual(summary["feeds_ok"], 2)
        self._run_ok("2026-11-03", "00:17")

        # 실패 회차 타임스탬프는 run_ts 에 기록되지 않아야 한다
        for h in fail_hours:
            self.assertNotIn(at("2026-11-02", f"{h:02d}:17"), self.state["meta"]["run_ts"])

        finalize_days(CFG, self.state, at("2026-11-04", "01:00"), self.data, log=lambda *_: None)
        days = {d["date"]: d for d in quality.read_days(self.data / "days.csv")}
        d2 = days["2026-11-02"]
        self.assertEqual(d2["runs"], "24")
        self.assertGreaterEqual(float(d2["coverage"]), CFG["coverage_min"])
        self.assertEqual(d2["max_gap_h"], "8.0")
        self.assertIn("gap_long", d2["flags"])
        self.assertEqual(d2["incomplete"], "1")

        health_path = self.data / "health" / "2026-11-02.csv"
        self.assertTrue(health_path.exists())
        with open(health_path, encoding="utf-8", newline="") as f:
            health_rows = {r["feed_id"]: r for r in csv.DictReader(f)}
        self.assertEqual(health_rows["a-eco"]["runs"], "24")
        self.assertEqual(health_rows["a-eco"]["ok_runs"], "17")
        self.assertEqual(health_rows["b-eco"]["runs"], "24")
        self.assertEqual(health_rows["b-eco"]["ok_runs"], "17")

    def test_http_304_not_modified_records_run_ts(self):
        self._seed_history(stories=2)
        self._run_ok("2026-11-01", "23:17")
        self._run_ok("2026-11-02", "00:17")
        for h in range(1, 24):
            self._clear_fixtures()
            now = at("2026-11-02", f"{h:02d}:17")
            for f in self.feeds:
                (self.fx / f"{f.id}.not_modified").write_text("", encoding="utf-8")
            summary = run_once(CFG, self.feeds, self.fetcher, self.state, now, RULES, log=lambda *_: None)
            self.assertEqual(summary["feeds_ok"], 2)
            self.assertIn(now, self.state["meta"]["run_ts"])
        self._run_ok("2026-11-03", "00:17")

        finalize_days(CFG, self.state, at("2026-11-04", "01:00"), self.data, log=lambda *_: None)
        days = {d["date"]: d for d in quality.read_days(self.data / "days.csv")}
        self.assertEqual(days["2026-11-02"]["max_gap_h"], "1.0")
        self.assertEqual(days["2026-11-02"]["flags"], "")
        self.assertEqual(days["2026-11-02"]["incomplete"], "0")

    def test_http_200_no_new_articles_records_run_ts(self):
        self._seed_history(stories=2)
        self._run_ok("2026-11-01", "23:17", unique_prefix="seed")
        for h in range(24):
            hhmm = f"{h:02d}:17"
            # 매 회차 같은 제목만 내려와 2회차 이후 new_stories == 0 이지만 HTTP 200 ok_fresh == 2
            summary = self._run_ok("2026-11-02", hhmm, unique_prefix="same-headline")
            self.assertEqual(summary["feeds_ok"], 2)
            if h > 0:
                self.assertEqual(summary["new_stories"], 0)
            self.assertIn(at("2026-11-02", hhmm), self.state["meta"]["run_ts"])
        self._run_ok("2026-11-03", "00:17", unique_prefix="next-day")

        finalize_days(CFG, self.state, at("2026-11-04", "01:00"), self.data, log=lambda *_: None)
        days = {d["date"]: d for d in quality.read_days(self.data / "days.csv")}
        self.assertEqual(days["2026-11-02"]["max_gap_h"], "1.0")
        self.assertEqual(days["2026-11-02"]["flags"], "")
        self.assertEqual(days["2026-11-02"]["incomplete"], "0")

    def test_partial_feed_success_records_run_ts(self):
        self._run_ok("2026-11-01", "23:17")
        for h in range(24):
            self._clear_fixtures()
            now = at("2026-11-02", f"{h:02d}:17")
            write_feed(self.fx, "a-eco", [(f"경제 반도체 단독 {h}", now - 600)])
            (self.fx / "b-eco.timeout").write_text("", encoding="utf-8")
            summary = run_once(CFG, self.feeds, self.fetcher, self.state, now, RULES, log=lambda *_: None)
            self.assertEqual(summary["feeds_ok"], 1)
            self.assertIn(now, self.state["meta"]["run_ts"])
        self._run_ok("2026-11-03", "00:17")

        finalize_days(CFG, self.state, at("2026-11-04", "01:00"), self.data, log=lambda *_: None)
        days = {d["date"]: d for d in quality.read_days(self.data / "days.csv")}
        d2 = days["2026-11-02"]
        self.assertEqual(d2["max_gap_h"], "1.0")
        self.assertEqual(d2["coverage"], "0.5")
        self.assertEqual(d2["flags"], "coverage_low")
        self.assertEqual(d2["incomplete"], "1")

    def test_recovery_after_total_failure_normalizes_following_day_gap(self):
        self._seed_history(stories=34)
        self._run_ok("2026-11-01", "23:17")
        fail_hours = set(range(8, 15))
        for h in range(24):
            hhmm = f"{h:02d}:17"
            if h in fail_hours:
                self._run_all_fail("2026-11-02", hhmm)
            else:
                self._run_ok("2026-11-02", hhmm)
        for h in range(24):
            self._run_ok("2026-11-03", f"{h:02d}:17")
        self._run_ok("2026-11-04", "00:17")

        finalize_days(CFG, self.state, at("2026-11-05", "01:00"), self.data, log=lambda *_: None)
        days = {d["date"]: d for d in quality.read_days(self.data / "days.csv")}
        self.assertEqual(days["2026-11-02"]["max_gap_h"], "8.0")
        self.assertIn("gap_long", days["2026-11-02"]["flags"])
        self.assertEqual(days["2026-11-02"]["incomplete"], "1")
        self.assertEqual(days["2026-11-03"]["max_gap_h"], "1.0")
        self.assertEqual(days["2026-11-03"]["flags"], "")
        self.assertEqual(days["2026-11-03"]["incomplete"], "0")

    def test_all_feeds_robots_blocked_expected_zero_behavior(self):
        self._run_ok("2026-11-01", "23:17")
        for h in range(24):
            self._clear_fixtures()
            now = at("2026-11-02", f"{h:02d}:17")
            for f in self.feeds:
                (self.fx / f"{f.id}.robots_blocked").write_text("", encoding="utf-8")
            summary = run_once(CFG, self.feeds, self.fetcher, self.state, now, RULES, log=lambda *_: None)
            # expected == 0 이므로 collect.py 종료 조건(feeds_expected and feeds_ok == 0)은 False 유지
            self.assertEqual(summary["feeds_expected"], 0)
            self.assertEqual(summary["feeds_ok"], 0)
            self.assertFalse(bool(summary["feeds_expected"] and summary["feeds_ok"] == 0))
            self.assertNotIn(now, self.state["meta"]["run_ts"])
        self._run_ok("2026-11-03", "00:17")

        finalize_days(CFG, self.state, at("2026-11-04", "01:00"), self.data, log=lambda *_: None)
        days = {d["date"]: d for d in quality.read_days(self.data / "days.csv")}
        d2 = days["2026-11-02"]
        self.assertEqual(d2["expected_feeds"], "0")
        self.assertEqual(d2["coverage"], "0.0")
        self.assertEqual(d2["max_gap_h"], "25.0")
        self.assertIn("coverage_low", d2["flags"])
        self.assertIn("gap_long", d2["flags"])
        self.assertEqual(d2["incomplete"], "1")


if __name__ == "__main__":
    unittest.main()
