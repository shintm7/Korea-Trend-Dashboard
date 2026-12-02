#!/usr/bin/env python3
"""읽기 전용 일별·주별 집계 및 신규·급증 후보 탐색 CLI.

  python scripts/analyze.py
  python scripts/analyze.py --day 2026-11-30 --min-ratio 3.0 --json

안내:
- min_articles=5, min_outlets=2 는 초기 탐색용 기본값이며 공식 트렌드 판정 기준이 아닙니다.
- recent_3d 는 최근 3개 완전 수집일 기준이며 달력상 연속 3일이라는 보장은 없습니다.
- stories(중복 제거된 기사 수)와 articles_sum(키워드별 기사 등장 횟수 합)은 서로 다른 지표입니다.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from radar import analyze  # noqa: E402
from radar.util import load_settings  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=(
            "읽기 전용 P1 분석 CLI (일별·주별 집계, 최초 등장 키워드, 21일 기준선 급증 후보). "
            "기본값 min_articles=5, min_outlets=2 는 초기 탐색용이며 공식 트렌드 판정 기준이 아닙니다. "
            "recent_3d 는 최근 3개 완전 수집일 기준(달력 연속 3일 보장 없음)이며, "
            "stories 와 articles_sum 은 서로 다른 지표입니다."
        )
    )
    ap.add_argument("--data-dir", default="data", help="수집 데이터 디렉터리 (읽기 전용, 기본값: data)")
    ap.add_argument("--config", default="config/settings.yaml", help="설정 파일 경로 (기본값: config/settings.yaml)")
    ap.add_argument("--day", default=None, help="분석 대상 날짜 YYYY-MM-DD (기본값: 최신 완전 수집일)")
    ap.add_argument("--no-aliases", action="store_true", help="읽기 시점 alias_map.json 병합 비활성화")
    ap.add_argument("--min-articles", type=int, default=analyze.DEFAULT_MIN_ARTICLES,
                    help=f"급증·신규 출현형 후보 최소 기사 수 (초기 탐색용, 기본값: {analyze.DEFAULT_MIN_ARTICLES})")
    ap.add_argument("--new-min-articles", type=int, default=analyze.DEFAULT_NEW_MIN_ARTICLES,
                    help=f"최초 등장 키워드 최소 기사 수 (기본값: {analyze.DEFAULT_NEW_MIN_ARTICLES})")
    ap.add_argument("--min-outlets", type=int, default=analyze.DEFAULT_MIN_OUTLETS,
                    help=f"다매체 최소 기준 (하한, 초기 탐색용, 기본값: {analyze.DEFAULT_MIN_OUTLETS})")
    ap.add_argument("--min-ratio", type=float, default=analyze.DEFAULT_MIN_RATIO,
                    help="일반 급증 후보(baseline_median > 0) 최소 증가 배수 (emerging_candidates 미적용)")
    ap.add_argument("--min-abs-increase", type=float, default=analyze.DEFAULT_MIN_ABS_INCREASE,
                    help="최소 절대 증가량 (articles - baseline_median)")
    ap.add_argument("--limit", type=int, default=analyze.DEFAULT_LIMIT,
                    help=f"항목별 최대 출력 수 (기본값: {analyze.DEFAULT_LIMIT})")
    ap.add_argument("--iso-week-min-complete", type=int, default=analyze.DEFAULT_ISO_WEEK_MIN_COMPLETE,
                    help=f"종료된 ISO 주의 normal 판정 최소 완전 수집일 수 (기본값: {analyze.DEFAULT_ISO_WEEK_MIN_COMPLETE})")
    ap.add_argument(
        "--group-emerging",
        action="store_true",
        help="신규 출현형 후보에 공백 기준 토큰 포함 그룹 표시 추가 (읽기 전용, 원본 통계 미합산)",
    )
    ap.add_argument("--json", action="store_true", help="JSON 형식으로 출력")
    return ap


def _fmt_recent(recent_3d: list[dict]) -> str:
    return " -> ".join(f"{r['date'][-5:]}:{r['articles']}({r['outlets']})" for r in recent_3d)


def format_text(res: dict) -> str:
    lines: list[str] = []
    day = res["target_day"]
    rel = res["reliability"]
    ds = res["daily_summary"]

    lines.append(f"=== P1 읽기 전용 분석: {day or '(데이터 없음)'} | ready={res['ready']} ===")
    lines.append(
        f"[신뢰도] 대상일={'불완전' if rel['target_incomplete'] else '완전'} "
        f"flags={rel['target_flags'] or '[]'} coverage={rel['target_coverage']} "
        f"runs={rel['target_runs']} max_gap_h={rel['target_max_gap_h']}"
    )
    lines.append(
        f"[기준선] 완전일 {rel['baseline_complete_days']}일 "
        f"({rel['baseline_start']}..{rel['baseline_end']}, 달력 {rel['baseline_calendar_days']}일, "
        f"구간 내 불완전일 {rel['incomplete_days_in_baseline_span']}일)"
    )

    if ds is not None:
        lines.append(
            f"[일별 요약] stories(중복제거 기사수)={ds['stories']} | "
            f"articles_sum(키워드 등장합)={ds['articles_sum']} | "
            f"keywords={ds['keyword_count']} (raw={ds['raw_keyword_count']}, "
            f">=2건={ds['keywords_ge_2']}, >=5건={ds['keywords_ge_5']}, 다매체={ds['multi_outlet_keywords']})"
        )

    nk = res["new_keywords"]
    lines.append(f"\n[최초 등장 키워드] status={nk['status']} count={len(nk['items'])}")
    for item in nk["items"][:10]:
        lines.append(f"  - {item['keyword']} | articles={item['articles']} outlets={item['outlets']}")

    lines.append(f"\n[일반 급증 후보 (baseline_median > 0)] count={len(res['surge_candidates'])}")
    for c in res["surge_candidates"][:15]:
        lines.append(
            f"  - {c['keyword']} | articles={c['articles']} outlets={c['outlets']} "
            f"med={c['baseline_median']} ratio={c['ratio']}x ({c['abs_increase']:+}) "
            f"recent_3d=[{_fmt_recent(c['recent_3d'])}]"
        )

    base_days_req = res["params"]["baseline_days_required"]
    lines.append(f"\n[신규 출현형 후보 (baseline_median == 0)] count={len(res['emerging_candidates'])}")
    for c in res["emerging_candidates"][:15]:
        lines.append(
            f"  - {c['keyword']} | articles={c['articles']} outlets={c['outlets']} "
            f"active={c['baseline_active_days']}/{base_days_req} mean={c['baseline_mean']} "
            f"recent_3d=[{_fmt_recent(c['recent_3d'])}]"
        )

    if "emerging_groups" in res:
        groups = res["emerging_groups"]
        lines.append(f"\n[신규 출현형 후보 그룹 (토큰 포함, 통계 미합산)] count={len(groups)}")
        for g in groups[:15]:
            rep = g["representative"]
            lines.append(
                f"  - {g['representative_keyword']} | articles={rep['articles']} outlets={rep['outlets']} "
                f"members={g['member_count']}"
            )
            if g["member_count"] > 1:
                for m in g["members"]:
                    lines.append(
                        f"      * {m['keyword']} | articles={m['articles']} outlets={m['outlets']}"
                    )

    lines.append(f"\n[주간 집계 요약] weeks={len(res['weekly_summary'])}")
    for w in res["weekly_summary"][-5:]:
        lines.append(
            f"  - {w['week']} ({w['week_start']}..{w['week_end']}) "
            f"status={w['week_status']} complete={w['complete_days']}/{w['recorded_days']}"
        )

    lines.append("\n[참고]")
    for v in res["notes"].values():
        lines.append(f"  * {v}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir)
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    cfg_path = Path(args.config)
    if not cfg_path.is_absolute():
        cfg_path = ROOT / cfg_path

    cfg = load_settings(cfg_path)
    try:
        res = analyze.analyze_day(
            data_dir,
            cfg=cfg,
            target_day=args.day,
            apply_aliases=not args.no_aliases,
            min_articles=args.min_articles,
            new_min_articles=args.new_min_articles,
            min_outlets=args.min_outlets,
            min_ratio=args.min_ratio,
            min_abs_increase=args.min_abs_increase,
            limit=args.limit,
            iso_week_min_complete=args.iso_week_min_complete,
            group_emerging=args.group_emerging,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_text(res))
    return 0


if __name__ == "__main__":
    sys.exit(main())
