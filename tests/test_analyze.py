import ast
import contextlib
import copy
import datetime as dt
import hashlib
import inspect
import io
import json
import random
import shutil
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

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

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
        self.assertIn("완전 수집일만 기준", notes["first_seen_complete_only"])

    def test_declining_and_flat_keywords_excluded_from_surge_candidates(self):
        base = dt.date(2026, 11, 1)
        specs = []
        for off in range(22):
            d = (base + dt.timedelta(days=off)).isoformat()
            if off < 21:
                rows = [
                    {"keyword": "하락키워드", "n": 1, "articles": 20, "outlets": 4},
                    {"keyword": "보합키워드", "n": 1, "articles": 10, "outlets": 3},
                    {"keyword": "증가키워드", "n": 1, "articles": 5, "outlets": 2},
                ]
            else:
                # 22일차: 모두 min_articles=5, min_outlets=2 이상이지만 하락(10<20)·보합(10==10)은 제외되어야 함
                rows = [
                    {"keyword": "하락키워드", "n": 1, "articles": 10, "outlets": 4},
                    {"keyword": "보합키워드", "n": 1, "articles": 10, "outlets": 3},
                    {"keyword": "증가키워드", "n": 1, "articles": 6, "outlets": 2},
                ]
            specs.append((d, 0, "", 100, rows))
        _build_synthetic_dataset(self.data, specs)

        res = analyze.analyze_day(self.data, cfg=CFG, target_day="2026-11-22")
        surge_kws = [c["keyword"] for c in res["surge_candidates"]]
        self.assertEqual(surge_kws, ["증가키워드"])
        self.assertEqual(res["surge_candidates"][0]["abs_increase"], 1.0)
        self.assertEqual(res["surge_candidates"][0]["ratio"], 1.2)

    def test_apply_aliases_false_sorts_top_keywords_descending(self):
        # 의도적으로 articles 비정렬 순서로 기록
        unsorted_rows = [
            {"keyword": "적음", "n": 1, "articles": 2, "outlets": 2},
            {"keyword": "많음", "n": 1, "articles": 15, "outlets": 5},
            {"keyword": "중간", "n": 1, "articles": 7, "outlets": 3},
        ]
        _build_synthetic_dataset(
            self.data,
            [("2026-11-01", 0, "", 50, unsorted_rows)],
            alias_map={"적음": "많음"},
        )
        res = analyze.analyze_day(self.data, cfg=CFG, target_day="2026-11-01", apply_aliases=False)
        ds = res["daily_summary"]
        self.assertEqual(ds["raw_keyword_count"], 3)
        self.assertEqual(ds["keyword_count"], 3)
        self.assertEqual([r["keyword"] for r in ds["top_keywords"]], ["많음", "중간", "적음"])

    def test_cli_text_json_no_aliases_and_dynamic_baseline_denom(self):
        # 커스텀 baseline_days_required=5 로 /21 하드코딩 제거 여부 및 CLI 텍스트/JSON/--no-aliases 확인
        custom_cfg = dict(CFG)
        custom_cfg["baseline_days_required"] = 5
        cfg_path = self.tmp / "settings.yaml"
        cfg_path.write_text(
            "\n".join(f"{k}: {json.dumps(v)}" for k, v in custom_cfg.items()) + "\n",
            encoding="utf-8",
        )
        base = dt.date(2026, 11, 1)
        specs = []
        for off in range(6):
            d = (base + dt.timedelta(days=off)).isoformat()
            if off < 5:
                rows = [{"keyword": "기존", "n": 1, "articles": 2, "outlets": 2}]
            else:
                rows = [
                    {"keyword": "기존", "n": 1, "articles": 10, "outlets": 4},
                    {"keyword": "두쫀쿠", "n": 1, "articles": 3, "outlets": 2},
                    {"keyword": "두바이 쫀득 쿠키", "n": 3, "articles": 3, "outlets": 3},
                ]
            specs.append((d, 0, "", 100, rows))
        _build_synthetic_dataset(self.data, specs, alias_map={"두쫀쿠": "두바이 쫀득 쿠키"})

        # 1) 텍스트 출력: +부호 및 active=../5 확인
        buf_txt = io.StringIO()
        with contextlib.redirect_stdout(buf_txt):
            rc = analyze_cli.main(["--data-dir", str(self.data), "--config", str(cfg_path)])
        self.assertEqual(rc, 0)
        txt = buf_txt.getvalue()
        self.assertIn("(+8.0)", txt)
        self.assertIn("active=0/5", txt)
        self.assertNotIn("/21", txt)

        # 2) --json 출력
        buf_json = io.StringIO()
        with contextlib.redirect_stdout(buf_json):
            rc_j = analyze_cli.main(["--data-dir", str(self.data), "--config", str(cfg_path), "--json"])
        self.assertEqual(rc_j, 0)
        payload = json.loads(buf_json.getvalue())
        self.assertTrue(payload["ready"])
        self.assertIn("두바이 쫀득 쿠키", [c["keyword"] for c in payload["emerging_candidates"]])

        # 3) --no-aliases 출력: 두쫀쿠(3)와 두바이 쫀득 쿠키(3)가 합쳐지지 않아 min_articles=5 에서 제외
        buf_na = io.StringIO()
        with contextlib.redirect_stdout(buf_na):
            rc_na = analyze_cli.main(["--data-dir", str(self.data), "--config", str(cfg_path), "--no-aliases", "--json"])
        self.assertEqual(rc_na, 0)
        payload_na = json.loads(buf_na.getvalue())
        self.assertFalse(payload_na["params"]["apply_aliases"])
        self.assertNotIn("두바이 쫀득 쿠키", [c["keyword"] for c in payload_na["emerging_candidates"]])

    def test_invalid_date_and_empty_data(self):
        _build_synthetic_dataset(self.data, [])
        # 빈 데이터
        res_empty = analyze.analyze_day(self.data, cfg=CFG)
        self.assertIsNone(res_empty["target_day"])
        self.assertFalse(res_empty["ready"])
        self.assertEqual(res_empty["new_keywords"]["status"], "no_data")
        self.assertIsNone(res_empty["daily_summary"])
        self.assertEqual(res_empty["weekly_summary"], [])

        # 잘못된 날짜 형식 -> ValueError & CLI SystemExit(2)
        for bad in ("2026/11/30", "2026-13-45", "not-a-date", "20261130"):
            with self.assertRaises(ValueError):
                analyze.analyze_day(self.data, cfg=CFG, target_day=bad)
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    analyze_cli.main(["--data-dir", str(self.data), "--day", bad])
                self.assertEqual(cm.exception.code, 2)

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

        # 실제 data/ 디렉터리 대상 읽기 전용 실행 전후 SHA-256 불변 검증
        real_data = ROOT / "data"
        if (real_data / "days.csv").exists():
            def tree_hash(d: Path) -> str:
                h = hashlib.sha256()
                for p in sorted(x for x in d.rglob("*") if x.is_file()):
                    h.update(p.relative_to(d).as_posix().encode("utf-8"))
                    h.update(b"\0")
                    h.update(p.read_bytes())
                    h.update(b"\0")
                return h.hexdigest()

            before = tree_hash(real_data)
            res = analyze.analyze_day(real_data, cfg=CFG)
            after = tree_hash(real_data)
            self.assertEqual(before, after)
            self.assertIsNotNone(res["target_day"])


def _make_cand(keyword: str, articles: int, outlets: int, *, n: int | None = None) -> dict:
    return {
        "keyword": keyword,
        "n": n if n is not None else len(keyword.split()) or 1,
        "articles": articles,
        "outlets": outlets,
        "baseline_median": 0.0,
        "baseline_mean": 0.0,
        "baseline_active_days": 0,
        "abs_increase": float(articles),
        "ratio": None,
        "recent_3d": [
            {"date": "2026-11-27", "articles": 0, "outlets": 0},
            {"date": "2026-11-29", "articles": 0, "outlets": 0},
            {"date": "2026-11-30", "articles": articles, "outlets": outlets},
        ],
    }


class TestEmergingTokenGrouping(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test_emerging_group_"))
        self.data = self.tmp / "data"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _assert_partition_and_stats_preserved(self, candidates: list[dict], groups: list[dict]) -> None:
        self.assertEqual(sum(g["member_count"] for g in groups), len(candidates))
        forbidden_sum_keys = {"total_articles", "articles_sum", "group_articles", "sum_articles", "estimated_articles"}
        flattened = []
        for g in groups:
            self.assertEqual(
                set(g.keys()),
                {"representative_keyword", "representative", "member_count", "members"},
            )
            self.assertFalse(forbidden_sum_keys & set(g.keys()))
            self.assertEqual(g["member_count"], len(g["members"]))
            self.assertEqual(g["representative_keyword"], g["representative"]["keyword"])
            self.assertEqual(g["representative"], g["members"][0])
            flattened.extend(g["members"])

        key_fn = lambda c: (-int(c["articles"]), -int(c["outlets"]), str(c["keyword"]))
        self.assertEqual(sorted(flattened, key=key_fn), sorted(candidates, key=key_fn))

    def test_exact_token_containment_and_multi_token(self):
        cands = [
            _make_cand("증안펀드", 81, 13),
            _make_cand("증안펀드 가동", 12, 6),
            _make_cand("증안펀드 규모", 8, 5),
            _make_cand("국빈", 34, 11),
            _make_cand("국빈 방문", 20, 11),
        ]
        groups = analyze.group_emerging_candidates(cands)
        self._assert_partition_and_stats_preserved(cands, groups)
        self.assertEqual([g["representative_keyword"] for g in groups], ["증안펀드", "국빈"])
        self.assertEqual([m["keyword"] for m in groups[0]["members"]], ["증안펀드", "증안펀드 가동", "증안펀드 규모"])
        self.assertEqual([m["keyword"] for m in groups[1]["members"]], ["국빈", "국빈 방문"])

    def test_substring_only_not_merged(self):
        cands = [
            _make_cand("트리플", 16, 9),
            _make_cand("트리", 7, 4),
            _make_cand("양키스", 10, 8),
            _make_cand("키스", 6, 3),
            _make_cand("소형카메라", 12, 9),
            _make_cand("소형 카메라", 5, 4),
        ]
        groups = analyze.group_emerging_candidates(cands)
        self._assert_partition_and_stats_preserved(cands, groups)
        self.assertEqual(len(groups), 6)
        self.assertTrue(all(g["member_count"] == 1 for g in groups))

    def test_different_token_order_merged(self):
        cands = [
            _make_cand("한덕수 헌법재판관 임명", 8, 7),
            _make_cand("헌법재판관 임명 한덕수", 9, 8),
        ]
        groups = analyze.group_emerging_candidates(cands)
        self._assert_partition_and_stats_preserved(cands, groups)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["representative_keyword"], "헌법재판관 임명 한덕수")
        self.assertEqual(groups[0]["member_count"], 2)

    def test_chained_containment_single_group(self):
        cands = [
            _make_cand("중국 국빈 방문", 5, 4),
            _make_cand("중국 국빈", 6, 5),
            _make_cand("국빈", 34, 11),
        ]
        groups = analyze.group_emerging_candidates(cands)
        self._assert_partition_and_stats_preserved(cands, groups)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["representative_keyword"], "국빈")
        self.assertEqual([m["keyword"] for m in groups[0]["members"]], ["국빈", "중국 국빈", "중국 국빈 방문"])

    def test_bridge_candidate_attaches_only_to_highest_priority_group(self):
        cands = [
            _make_cand("혼인", 10, 8),
            _make_cand("출생신고서", 10, 8),
            _make_cand("출생신고서 혼인", 8, 7),
        ]
        groups = analyze.group_emerging_candidates(cands)
        self._assert_partition_and_stats_preserved(cands, groups)
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0]["representative_keyword"], "출생신고서")
        self.assertEqual([m["keyword"] for m in groups[0]["members"]], ["출생신고서", "출생신고서 혼인"])
        self.assertEqual(groups[1]["representative_keyword"], "혼인")
        self.assertEqual([m["keyword"] for m in groups[1]["members"]], ["혼인"])

    def test_standalone_and_empty_token_keyword(self):
        cands = [
            _make_cand("카드포인트", 11, 7),
            _make_cand("   ", 6, 3),
            _make_cand("월요일", 19, 3),
        ]
        groups = analyze.group_emerging_candidates(cands)
        self._assert_partition_and_stats_preserved(cands, groups)
        self.assertEqual(len(groups), 3)
        self.assertTrue(all(g["member_count"] == 1 for g in groups))

    def test_representative_tie_breakers(self):
        # 1) outlets 내림차순
        g1 = analyze.group_emerging_candidates([_make_cand("테스트", 10, 5), _make_cand("테스트 케이스", 10, 8)])
        self.assertEqual(g1[0]["representative_keyword"], "테스트 케이스")
        # 2) articles·outlets 동률 시 keyword 사전순 오름차순
        g2 = analyze.group_emerging_candidates([_make_cand("가 나", 10, 8), _make_cand("가", 10, 8)])
        self.assertEqual(g2[0]["representative_keyword"], "가")

    def test_input_order_invariance_and_immutability(self):
        base = [
            _make_cand("국빈", 34, 11),
            _make_cand("국빈 방문", 20, 11),
            _make_cand("중국 국빈 방문", 6, 5),
            _make_cand("헌법재판관", 22, 11),
            _make_cand("헌법재판관 임명", 21, 10),
            _make_cand("카드포인트", 11, 7),
        ]
        expected = analyze.group_emerging_candidates(base)

        rng = random.Random(42)
        for perm in (list(reversed(base)), *(rng.sample(base, len(base)) for _ in range(4))):
            snapshot = copy.deepcopy(perm)
            actual = analyze.group_emerging_candidates(perm)
            self.assertEqual(actual, expected)
            self.assertEqual(perm, snapshot)

        # 반환 객체 수정이 원본 입력에 영향 주지 않음
        expected[0]["representative"]["articles"] = 9999
        self.assertEqual(base[0]["articles"], 34)

    def test_empty_input_and_duplicate_keywords_preserved(self):
        self.assertEqual(analyze.group_emerging_candidates([]), [])
        dups = [_make_cand("국빈", 34, 11), _make_cand("국빈", 34, 11), _make_cand("국빈 방문", 20, 11)]
        groups = analyze.group_emerging_candidates(dups)
        self._assert_partition_and_stats_preserved(dups, groups)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["member_count"], 3)

    def test_analyze_day_opt_in_compatibility_and_limit_after_grouping(self):
        base = dt.date(2026, 11, 1)
        specs = []
        for off in range(22):
            d = (base + dt.timedelta(days=off)).isoformat()
            if off < 21:
                rows = [{"keyword": "기존급증", "n": 1, "articles": 2, "outlets": 2}]
            else:
                rows = [
                    {"keyword": "기존급증", "n": 1, "articles": 20, "outlets": 6},
                    {"keyword": "국빈", "n": 1, "articles": 30, "outlets": 10},
                    {"keyword": "헌법재판관", "n": 1, "articles": 25, "outlets": 9},
                    {"keyword": "카드포인트", "n": 1, "articles": 15, "outlets": 7},
                    {"keyword": "국빈 방문", "n": 2, "articles": 6, "outlets": 4},
                    {"keyword": "중국 국빈 방문", "n": 3, "articles": 5, "outlets": 3},
                ]
            specs.append((d, 0, "", 100, rows))
        _build_synthetic_dataset(self.data, specs)

        cfg_path = self.tmp / "settings.yaml"
        cfg_path.write_text(
            "\n".join(f"{k}: {json.dumps(v)}" for k, v in CFG.items()) + "\n",
            encoding="utf-8",
        )

        # 기본 호출은 emerging_groups 키를 포함하지 않으며 limit=3 적용
        res_default = analyze.analyze_day(self.data, cfg=CFG, limit=3)
        self.assertNotIn("emerging_groups", res_default)
        self.assertEqual([c["keyword"] for c in res_default["emerging_candidates"]], ["국빈", "헌법재판관", "카드포인트"])

        # group_emerging=True + limit=3: 전체 5개 신규 후보를 먼저 그룹핑한 뒤 상위 3개 그룹 반환
        # limit 밖(4, 5위)에 있던 '국빈 방문', '중국 국빈 방문'이 '국빈' 그룹에 보존되어야 함
        res_grouped = analyze.analyze_day(self.data, cfg=CFG, limit=3, group_emerging=True)
        self.assertEqual(res_grouped["surge_candidates"], res_default["surge_candidates"])
        self.assertEqual(res_grouped["emerging_candidates"], res_default["emerging_candidates"])
        self.assertEqual(res_grouped["params"], res_default["params"])
        self.assertIn("emerging_groups", res_grouped)
        groups = res_grouped["emerging_groups"]
        self.assertEqual([g["representative_keyword"] for g in groups], ["국빈", "헌법재판관", "카드포인트"])
        self.assertEqual([m["keyword"] for m in groups[0]["members"]], ["국빈", "국빈 방문", "중국 국빈 방문"])

        # CLI 기본 실행 호환성 + --group-emerging 텍스트/JSON 확인
        buf_cli_def = io.StringIO()
        with contextlib.redirect_stdout(buf_cli_def):
            rc_def = analyze_cli.main(["--data-dir", str(self.data), "--config", str(cfg_path), "--limit", "3", "--json"])
        self.assertEqual(rc_def, 0)
        self.assertNotIn("emerging_groups", json.loads(buf_cli_def.getvalue()))

        buf_cli_grp_json = io.StringIO()
        with contextlib.redirect_stdout(buf_cli_grp_json):
            rc_gj = analyze_cli.main(
                ["--data-dir", str(self.data), "--config", str(cfg_path), "--limit", "3", "--group-emerging", "--json"]
            )
        self.assertEqual(rc_gj, 0)
        gj_payload = json.loads(buf_cli_grp_json.getvalue())
        self.assertEqual(len(gj_payload["emerging_groups"]), 3)
        self.assertEqual(len(gj_payload["emerging_groups"][0]["members"]), 3)

        buf_cli_grp_txt = io.StringIO()
        with contextlib.redirect_stdout(buf_cli_grp_txt):
            rc_gt = analyze_cli.main(
                ["--data-dir", str(self.data), "--config", str(cfg_path), "--limit", "3", "--group-emerging"]
            )
        self.assertEqual(rc_gt, 0)
        txt = buf_cli_grp_txt.getvalue()
        self.assertIn("[신규 출현형 후보 그룹 (토큰 포함, 통계 미합산)] count=3", txt)
        self.assertIn("국빈 방문 | articles=6 outlets=4", txt)


if __name__ == "__main__":
    unittest.main()
