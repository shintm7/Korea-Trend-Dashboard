import ast
import datetime as dt
import hashlib
import inspect
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from radar import alias, analyze, quality, store  # noqa: E402
from radar.util import load_settings  # noqa: E402
from scripts import analyze as analyze_cli  # noqa: E402

CFG = load_settings()


def _build_synthetic_dataset(
    data_dir: Path,
    days_spec: list[tuple[str, int, str, int, list[dict]]],
    alias_map: dict | None = None,
) -> None:
    day_rows = []
    for day, inc, flags, stories, kw_rows in days_spec:
        day_rows.append(
            {
                "date": day,
                "stories": stories,
                "politics_dropped": 0,
                "keywords_stored": len(kw_rows),
                "keywords_below_min": 0,
                "runs": 24,
                "expected_feeds": 10,
                "coverage": 1.0 if inc == 0 else 0.95,
                "stale_feed_runs": 0,
                "max_gap_h": 1.0,
                "incomplete": inc,
                "flags": flags,
            }
        )
        store.write_daily(data_dir, day, kw_rows, gz=True)
    quality.write_days(data_dir / "days.csv", day_rows)
    if alias_map is not None:
        alias.save_json(data_dir / "aliases" / "alias_map.json", alias_map)


class AnalyzeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.data = self.tmp / "data"

    def _make_22_complete_plus_incomplete(self):
        # 2026-11-01 .. 2026-11-26 (22 complete + 4 incomplete)
        # Complete days: 22 days (indices 0..21), so index 21 (2026-11-26) has 21 complete baseline days.
        base = dt.date(2026, 11, 1)
        specs = []
        comp_idx = 0
        # Incomplete days on day offsets 3, 10, 17, 23 (saturdays/outages)
        incomp_offsets = {3, 10, 17, 23}
        for off in range(26):
            d = (base + dt.timedelta(days=off)).isoformat()
            if off in incomp_offsets:
                # Polluting high counts on incomplete days must be ignored everywhere
                specs.append(
                    (
                        d,
                        1,
                        "volume_low",
                        15,
                        [
                            {"keyword": "불완전오염", "n": 1, "articles": 99, "outlets": 9},
                            {"keyword": "주말노이즈", "n": 1, "articles": 50, "outlets": 5},
                        ],
                    )
                )
                continue

            rows = []
            # 1) Active 15 of 21 baseline days (>=11 => median > 0)
            if comp_idx < 21 and comp_idx >= 6:
                rows.append({"keyword": "급증키워드", "n": 1, "articles": 2, "outlets": 2})
            elif comp_idx == 21:
                rows.append({"keyword": "급증키워드", "n": 1, "articles": 14, "outlets": 6})

            # 2) Active 11 of 21 baseline days (boundary: median > 0)
            if comp_idx < 21 and comp_idx >= 10:
                rows.append({"keyword": "경계11일", "n": 1, "articles": 3, "outlets": 2})
            elif comp_idx == 21:
                rows.append({"keyword": "경계11일", "n": 1, "articles": 12, "outlets": 4})

            # 3) Active 10 of 21 baseline days (boundary: median == 0)
            if comp_idx < 21 and comp_idx >= 11:
                rows.append({"keyword": "경계10일", "n": 1, "articles": 4, "outlets": 2})
            elif comp_idx == 21:
                rows.append({"keyword": "경계10일", "n": 1, "articles": 10, "outlets": 4})

            # 4) Active 9 of 21 baseline days (median == 0)
            if comp_idx < 21 and comp_idx >= 12:
                rows.append({"keyword": "출현9일", "n": 1, "articles": 5, "outlets": 2})
            elif comp_idx == 21:
                rows.append({"keyword": "출현9일", "n": 1, "articles": 9, "outlets": 3})

            # 5) Active 0 of 21 baseline days -> brand new on day 21
            if comp_idx == 21:
                rows.append({"keyword": "최초다매체", "n": 1, "articles": 6, "outlets": 3})
                rows.append({"keyword": "최초단일매체", "n": 1, "articles": 8, "outlets": 1})
                rows.append({"keyword": "두쫀쿠", "n": 1, "articles": 4, "outlets": 2})
                rows.append({"keyword": "두바이 쫀득 쿠키", "n": 3, "articles": 3, "outlets": 3})

            # Baseline steady keyword every complete day
            rows.append({"keyword": "상시키워드", "n": 1, "articles": 2, "outlets": 2})
            specs.append((d, 0, "", 100 + comp_idx, rows))
            comp_idx += 1

        _build_synthetic_dataset(
            self.data,
            specs,
            alias_map={"두쫀쿠": "두바이 쫀득 쿠키"},
        )
        return specs

    def test_21d_baseline_median_boundaries_and_candidate_split(self):
        self._make_22_complete_plus_incomplete()
        res = analyze.analyze_day(self.data, cfg=CFG, target_day="2026-11-26")
        self.assertTrue(res["ready"])
        self.assertEqual(res["reliability"]["baseline_complete_days"], 21)

        surge_by_kw = {c["keyword"]: c for c in res["surge_candidates"]}
        emerg_by_kw = {c["keyword"]: c for c in res["emerging_candidates"]}

        # 15일·11일 등장은 중앙값 > 0 -> surge_candidates
        self.assertIn("급증키워드", surge_by_kw)
        self.assertEqual(surge_by_kw["급증키워드"]["baseline_active_days"], 15)
        self.assertEqual(surge_by_kw["급증키워드"]["baseline_median"], 2.0)
        self.assertEqual(surge_by_kw["급증키워드"]["ratio"], 7.0)
        self.assertEqual(surge_by_kw["급증키워드"]["abs_increase"], 12.0)

        self.assertIn("경계11일", surge_by_kw)
        self.assertEqual(surge_by_kw["경계11일"]["baseline_active_days"], 11)
        self.assertEqual(surge_by_kw["경계11일"]["baseline_median"], 3.0)
        self.assertEqual(surge_by_kw["경계11일"]["ratio"], 4.0)

        # 10일·9일·0일 등장은 중앙값 == 0.0 -> emerging_candidates (ratio is None)
        self.assertIn("경계10일", emerg_by_kw)
        self.assertEqual(emerg_by_kw["경계10일"]["baseline_active_days"], 10)
        self.assertEqual(emerg_by_kw["경계10일"]["baseline_median"], 0.0)
        self.assertIsNone(emerg_by_kw["경계10일"]["ratio"])

        self.assertIn("출현9일", emerg_by_kw)
        self.assertEqual(emerg_by_kw["출현9일"]["baseline_active_days"], 9)
        self.assertEqual(emerg_by_kw["출현9일"]["baseline_median"], 0.0)
        self.assertIsNone(emerg_by_kw["출현9일"]["ratio"])

        self.assertIn("최초다매체", emerg_by_kw)
        self.assertEqual(emerg_by_kw["최초다매체"]["baseline_active_days"], 0)
        self.assertIsNone(emerg_by_kw["최초다매체"]["ratio"])

        # 단일 매체 키워드는 min_outlets=2 에 의해 제외
        self.assertNotIn("최초단일매체", surge_by_kw)
        self.assertNotIn("최초단일매체", emerg_by_kw)

        # 불완전일(2026-11-24)은 recent_3d 와 기준선에서 제외됨
        recent_dates = [r["date"] for r in surge_by_kw["급증키워드"]["recent_3d"]]
        self.assertEqual(recent_dates, ["2026-11-23", "2026-11-25", "2026-11-26"])

    def test_min_ratio_and_min_abs_increase_filters(self):
        self._make_22_complete_plus_incomplete()
        # min_ratio=5.0 은 surge_candidates 에만 적용되고 emerging_candidates 에는 적용되지 않음
        res = analyze.analyze_day(
            self.data, cfg=CFG, target_day="2026-11-26", min_ratio=5.0, min_abs_increase=8.0
        )
        surge_kws = [c["keyword"] for c in res["surge_candidates"]]
        emerg_kws = [c["keyword"] for c in res["emerging_candidates"]]

        self.assertEqual(surge_kws, ["급증키워드"])  # 경계11일(ratio=4.0) 제외
        self.assertIn("경계10일", emerg_kws)  # abs_increase=10.0 >= 8.0, min_ratio 미적용
        self.assertIn("출현9일", emerg_kws)   # abs_increase=9.0 >= 8.0
        self.assertNotIn("최초다매체", emerg_kws)  # abs_increase=6.0 < 8.0

    def test_alias_map_applied_at_read_time_without_mutating_files(self):
        self._make_22_complete_plus_incomplete()
        daily_file = self.data / "daily" / "2026-11-26.csv.gz"
        before_bytes = daily_file.read_bytes()

        res = analyze.analyze_day(self.data, cfg=CFG, target_day="2026-11-26")
        self.assertEqual(daily_file.read_bytes(), before_bytes)

        emerg_by_kw = {c["keyword"]: c for c in res["emerging_candidates"]}
        self.assertIn("두바이 쫀득 쿠키", emerg_by_kw)
        self.assertEqual(emerg_by_kw["두바이 쫀득 쿠키"]["articles"], 7)  # 4 + 3
        self.assertEqual(emerg_by_kw["두바이 쫀득 쿠키"]["outlets"], 3)   # max(2, 3)

        # daily_summary 의 raw_articles_sum == articles_sum 불변성 확인
        ds = res["daily_summary"]
        raw_rows = store.read_daily(self.data, "2026-11-26", min_articles=1)
        self.assertEqual(ds["raw_keyword_count"], len(raw_rows))
        self.assertEqual(ds["raw_articles_sum"], sum(r["articles"] for r in raw_rows))
        self.assertEqual(ds["articles_sum"], ds["raw_articles_sum"])
        self.assertNotEqual(ds["stories"], ds["articles_sum"])

    def test_initial_complete_day_and_new_keywords(self):
        self._make_22_complete_plus_incomplete()
        # 최초 완전 수집일(2026-11-01)은 이전 비교 데이터가 없어 확정 제외
        res_first = analyze.analyze_day(self.data, cfg=CFG, target_day="2026-11-01")
        self.assertFalse(res_first["ready"])
        self.assertEqual(res_first["new_keywords"], {"status": "initial_day_unverified", "items": []})

        # 마지막 완전일(2026-11-26)은 다매체 신규 키워드만 반환
        res_last = analyze.analyze_day(self.data, cfg=CFG, target_day="2026-11-26")
        self.assertEqual(res_last["new_keywords"]["status"], "ok")
        nk_kws = {i["keyword"] for i in res_last["new_keywords"]["items"]}
        self.assertIn("최초다매체", nk_kws)
        self.assertNotIn("최초단일매체", nk_kws)

    def test_incomplete_target_day_rejected_and_20d_gate(self):
        self._make_22_complete_plus_incomplete()
        # 20일차 완전일(2026-11-23, index 19) -> 기준선 19일 < 21 => ready=False
        res_20 = analyze.analyze_day(self.data, cfg=CFG, target_day="2026-11-23")
        self.assertFalse(res_20["ready"])
        self.assertEqual(res_20["surge_candidates"], [])
        self.assertEqual(res_20["emerging_candidates"], [])

        # 불완전일(2026-11-24) -> target_incomplete=True, 급증 판정 거부 + 직전 완전일 기준선(20일) 보존
        res_inc = analyze.analyze_day(self.data, cfg=CFG, target_day="2026-11-24")
        self.assertFalse(res_inc["ready"])
        self.assertTrue(res_inc["reliability"]["target_incomplete"])
        self.assertEqual(res_inc["reliability"]["target_flags"], ["volume_low"])
        self.assertEqual(res_inc["new_keywords"]["status"], "target_not_complete")
        self.assertEqual(res_inc["surge_candidates"], [])
        self.assertEqual(res_inc["emerging_candidates"], [])
        self.assertEqual(res_inc["reliability"]["baseline_complete_days"], 20)
        self.assertEqual(res_inc["reliability"]["baseline_start"], "2026-11-01")
        self.assertEqual(res_inc["reliability"]["baseline_end"], "2026-11-23")

    def test_incomplete_target_day_after_22_complete_days_caps_baseline_at_21(self):
        specs = self._make_22_complete_plus_incomplete()
        # 22개 완전 수집일 이후 불완전일(2026-11-27) 추가
        specs.append(("2026-11-27", 1, "volume_low", 10, [{"keyword": "주말", "n": 1, "articles": 10, "outlets": 2}]))
        _build_synthetic_dataset(self.data, specs)

        res = analyze.analyze_day(self.data, cfg=CFG, target_day="2026-11-27")
        self.assertFalse(res["ready"])
        self.assertTrue(res["reliability"]["target_incomplete"])
        self.assertEqual(res["surge_candidates"], [])
        self.assertEqual(res["emerging_candidates"], [])
        self.assertEqual(res["reliability"]["baseline_complete_days"], 21)
        self.assertEqual(res["reliability"]["baseline_start"], "2026-11-02")
        self.assertEqual(res["reliability"]["baseline_end"], "2026-11-26")

    def test_weekly_aggregation_statuses(self):
        # 2026-W45 (2026-11-02 Mon .. 2026-11-08 Sun): 2일만 완전 => low_complete_days
        # 2026-W46 (2026-11-09 Mon .. 2026-11-15 Sun): 평일 5일 완전 + 주말 2일 불완전 => normal
        # 2026-W47 (2026-11-16 Mon .. 2026-11-22 Sun): 2026-11-17 까지만 기록 => in_progress
        specs = [
            ("2026-11-02", 0, "", 100, [{"keyword": "가을", "n": 1, "articles": 4, "outlets": 2}]),
            ("2026-11-03", 0, "", 100, [{"keyword": "가을", "n": 1, "articles": 6, "outlets": 3}]),
            ("2026-11-04", 1, "volume_low", 20, [{"keyword": "오염", "n": 1, "articles": 99, "outlets": 9}]),
            ("2026-11-09", 0, "", 100, [{"keyword": "겨울", "n": 1, "articles": 3, "outlets": 2}]),
            ("2026-11-10", 0, "", 100, [{"keyword": "겨울", "n": 1, "articles": 3, "outlets": 2}]),
            ("2026-11-11", 0, "", 100, [{"keyword": "겨울", "n": 1, "articles": 3, "outlets": 4}]),
            ("2026-11-12", 0, "", 100, [{"keyword": "겨울", "n": 1, "articles": 3, "outlets": 2}]),
            ("2026-11-13", 0, "", 100, [{"keyword": "겨울", "n": 1, "articles": 3, "outlets": 2}]),
            ("2026-11-14", 1, "volume_low", 20, [{"keyword": "주말오염", "n": 1, "articles": 99, "outlets": 9}]),
            ("2026-11-15", 1, "volume_low", 20, [{"keyword": "주말오염", "n": 1, "articles": 99, "outlets": 9}]),
            ("2026-11-16", 0, "", 100, [{"keyword": "진행중", "n": 1, "articles": 5, "outlets": 2}]),
            ("2026-11-17", 0, "", 100, [{"keyword": "진행중", "n": 1, "articles": 5, "outlets": 2}]),
        ]
        _build_synthetic_dataset(self.data, specs)
        res = analyze.analyze_day(self.data, cfg=CFG, iso_week_min_complete=3)
        by_week = {w["week"]: w for w in res["weekly_summary"]}

        self.assertEqual(by_week["2026-W45"]["week_status"], "low_complete_days")
        self.assertEqual(by_week["2026-W45"]["complete_days"], 2)
        self.assertEqual(by_week["2026-W45"]["top_keywords"][0]["articles_sum"], 10)

        self.assertEqual(by_week["2026-W46"]["week_status"], "normal")
        self.assertEqual(by_week["2026-W46"]["complete_days"], 5)
        self.assertEqual(by_week["2026-W46"]["incomplete_days"], 2)
        w46_kw = by_week["2026-W46"]["top_keywords"][0]
        self.assertEqual(w46_kw["keyword"], "겨울")
        self.assertEqual(w46_kw["articles_sum"], 15)
        self.assertEqual(w46_kw["max_daily_outlets"], 4)
        self.assertNotIn("n", w46_kw)
        self.assertEqual(
            set(w46_kw.keys()),
            {"keyword", "articles_sum", "articles_avg_per_complete_day", "max_daily_outlets", "active_days_in_week"},
        )

        self.assertEqual(by_week["2026-W47"]["week_status"], "in_progress")

    def test_cli_defaults_match_analyze_day_and_notes_present(self):
        sig = inspect.signature(analyze.analyze_day)
        args = analyze_cli.build_parser().parse_args([])
        self.assertEqual(args.min_articles, sig.parameters["min_articles"].default)
        self.assertEqual(args.new_min_articles, sig.parameters["new_min_articles"].default)
        self.assertEqual(args.min_outlets, sig.parameters["min_outlets"].default)
        self.assertEqual(args.min_ratio, sig.parameters["min_ratio"].default)
        self.assertEqual(args.min_abs_increase, sig.parameters["min_abs_increase"].default)
        self.assertEqual(args.limit, sig.parameters["limit"].default)
        self.assertEqual(args.iso_week_min_complete, sig.parameters["iso_week_min_complete"].default)
        self.assertEqual(not args.no_aliases, sig.parameters["apply_aliases"].default)

        notes = analyze.analysis_notes()
        self.assertIn("연속 3일", notes["recent_3d"])
        self.assertIn("stories", notes["stories_vs_articles_sum"])
        self.assertIn("articles_sum", notes["stories_vs_articles_sum"])
        self.assertIn("초기 탐색용", notes["exploratory_defaults"])

    def test_module_isolation_and_real_data_readonly(self):
        # radar/analyze.py 는 display / pipeline 을 import 하지 않으며,
        # pipeline / store / quality / display 도 analyze 를 import 하지 않는다.
        def imported_names(path: Path) -> set[str]:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names.update(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom):
                    if node.module:
                        names.add(node.module)
                    names.update(a.name for a in node.names)
            return names

        analyze_imports = imported_names(ROOT / "radar" / "analyze.py")
        self.assertFalse({"display", "radar.display", "pipeline", "radar.pipeline"} & analyze_imports)
        for mod in ("pipeline.py", "store.py", "quality.py", "display.py"):
            self.assertFalse({"analyze", "radar.analyze"} & imported_names(ROOT / "radar" / mod))


if __name__ == "__main__":
    unittest.main()
