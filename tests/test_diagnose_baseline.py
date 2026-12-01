import csv
import datetime as dt
import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from radar import quality, store  # noqa: E402
from radar.util import load_settings  # noqa: E402
from scripts.diagnose_baseline import analyze_baseline  # noqa: E402


def _snapshot_tree(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _write_health(data_dir: Path, day: str, rows: list[dict]) -> None:
    p = data_dir / "health" / f"{day}.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    fields = ["feed_id", "runs", "ok_runs", "stale_runs", "items_new", "last_status", "last_error"]
    with open(p, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def _seed_baseline_dir(tmp: Path, complete_count: int = 21) -> tuple[Path, Path, Path]:
    data_dir = tmp / "data"
    feeds_path = tmp / "feeds.yaml"
    cfg_path = tmp / "settings.yaml"

    cfg = load_settings()
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    feeds_path.write_text(
        yaml.safe_dump(
            {
                "feeds": [
                    {"id": "a-eco", "pub": "a", "name": "A", "section": "economy", "title": "경제", "url": "u1", "enabled": True},
                    {"id": "b-eco", "pub": "b", "name": "B", "section": "economy", "title": "경제", "url": "u2", "enabled": True},
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    start = dt.date(2026, 11, 1)
    day_rows = []
    for i in range(complete_count + 1):
        day = (start + dt.timedelta(days=i)).isoformat()
        is_incomplete = i == 0
        rows = [
            {"keyword": "공통키워드", "n": 1, "articles": 3, "outlets": 2},
            {"keyword": f"단독{i}", "n": 1, "articles": 1, "outlets": 1},
        ]
        # 재등장 키워드: 완전일 인덱스 1, 3에 등장 (인덱스 2는 결측 -> 재등장)
        if not is_incomplete and i in (1, 3):
            rows.append({"keyword": "재등장키워드", "n": 1, "articles": 2, "outlets": 2})
        # 탐색 급증 후보: 완전일 인덱스 10에서 급증
        if not is_incomplete and i == 10:
            rows.append({"keyword": "급증후보", "n": 1, "articles": 6, "outlets": 2})

        store.write_daily(data_dir, day, rows, gz=True)
        _write_health(
            data_dir,
            day,
            [
                {"feed_id": "a-eco", "runs": 24, "ok_runs": 24, "stale_runs": 0, "items_new": 10, "last_status": "ok", "last_error": ""},
                {"feed_id": "b-eco", "runs": 24, "ok_runs": 23, "stale_runs": 1, "items_new": 8, "last_status": "ok", "last_error": ""},
            ],
        )
        day_rows.append(
            {
                "date": day,
                "stories": 50 if is_incomplete else 100,
                "politics_dropped": 2,
                "keywords_stored": len(rows),
                "keywords_below_min": 0,
                "runs": 24,
                "expected_feeds": 2,
                "coverage": 0.98,
                "stale_feed_runs": 1,
                "max_gap_h": 1.0,
                "incomplete": 1 if is_incomplete else 0,
                "flags": "volume_low" if is_incomplete else "",
            }
        )
    quality.write_days(data_dir / "days.csv", day_rows)
    return data_dir, cfg_path, feeds_path


class DiagnoseBaselineTests(unittest.TestCase):
    def test_fails_when_below_21_complete_days_or_missing_files(self):
        tmp = Path(tempfile.mkdtemp())
        data_dir, cfg_path, feeds_path = _seed_baseline_dir(tmp, complete_count=20)
        cfg = load_settings(cfg_path)
        with self.assertRaises(RuntimeError):
            analyze_baseline(data_dir, cfg, feeds_path)

        tmp2 = Path(tempfile.mkdtemp())
        data2, cfg2_p, feeds2_p = _seed_baseline_dir(tmp2, complete_count=21)
        (data2 / "health" / "2026-11-05.csv").unlink()
        with self.assertRaises(FileNotFoundError):
            analyze_baseline(data2, load_settings(cfg2_p), feeds2_p)

    def test_outputs_metrics_and_preserves_data_dir(self):
        tmp = Path(tempfile.mkdtemp())
        data_dir, cfg_path, feeds_path = _seed_baseline_dir(tmp, complete_count=21)
        out_dir = tmp / "out"
        before_snap = _snapshot_tree(data_dir)

        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "diagnose_baseline.py"),
                "--data-dir",
                str(data_dir),
                "--config",
                str(cfg_path),
                "--feeds",
                str(feeds_path),
                "--out-dir",
                str(out_dir),
                "--min-total-articles",
                "1",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(_snapshot_tree(data_dir), before_snap)

        created = sorted(p.name for p in out_dir.iterdir())
        self.assertEqual(created, ["daily_quality.csv", "keyword_summary.csv", "report.md"])

        with open(out_dir / "keyword_summary.csv", encoding="utf-8", newline="") as f:
            kw_map = {r["keyword"]: r for r in csv.DictReader(f)}

        self.assertEqual(kw_map["공통키워드"]["active_days"], "21")
        self.assertEqual(kw_map["공통키워드"]["reappeared"], "0")
        self.assertEqual(kw_map["재등장키워드"]["active_days"], "2")
        self.assertEqual(kw_map["재등장키워드"]["span_days"], "3")
        self.assertEqual(kw_map["재등장키워드"]["reappeared"], "1")

        report_text = (out_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("21/21", report_text)
        self.assertIn("급증후보", report_text)
        self.assertIn("`2026-11-09`~`2026-11-22`", report_text)
        self.assertIn("프로덕션 알고리즘의 성능·정확도 검증 결과가 아니다", report_text)
        self.assertIn("`(날짜, 키워드)` 이벤트", report_text)
        self.assertIn("연속 달력 21일이 아님", report_text)
        self.assertIn("max_daily_outlets", report_text)

    def test_fixes_analysis_to_first_21_complete_days_even_with_extra_days(self):
        tmp = Path(tempfile.mkdtemp())
        data_dir, cfg_path, feeds_path = _seed_baseline_dir(tmp, complete_count=24)
        # 22번째 완전일 이후(인덱스 22~24)에만 등장하는 센티넬 키워드 추가
        extra_day = "2026-11-23"
        extra_rows = store.read_daily(data_dir, extra_day) + [
            {"keyword": "이후날짜전용키워드", "n": 1, "articles": 12, "outlets": 2}
        ]
        store.write_daily(data_dir, extra_day, extra_rows, gz=True)

        out_dir = tmp / "out_extra"
        proc = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "diagnose_baseline.py"),
                "--data-dir",
                str(data_dir),
                "--config",
                str(cfg_path),
                "--feeds",
                str(feeds_path),
                "--out-dir",
                str(out_dir),
                "--min-total-articles",
                "1",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        with open(out_dir / "daily_quality.csv", encoding="utf-8", newline="") as f:
            dq_rows = list(csv.DictReader(f))
        self.assertEqual(dq_rows[-1]["date"], "2026-11-22")
        self.assertEqual(len(dq_rows), 22)
        self.assertEqual(sum(1 for r in dq_rows if r["incomplete"] == "0"), 21)

        with open(out_dir / "keyword_summary.csv", encoding="utf-8", newline="") as f:
            kw_map = {r["keyword"]: r for r in csv.DictReader(f)}
        self.assertNotIn("이후날짜전용키워드", kw_map)
        self.assertEqual(kw_map["공통키워드"]["active_days"], "21")

        report_text = (out_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("2026-11-02` ~ `2026-11-22`", report_text)
        self.assertNotIn("이후날짜전용키워드", report_text)
        self.assertNotIn("2026-11-23", report_text)


if __name__ == "__main__":
    unittest.main()
