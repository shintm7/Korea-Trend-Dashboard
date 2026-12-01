#!/usr/bin/env python3
"""21일 완전 기준선 데이터 진단 스크립트 (읽기 전용).

기존 수집 파이프라인(`radar/pipeline.py`, `scripts/collect.py`)과 분리되어 동작하며,
`data/` 및 `config/` 원본을 절대 수정하지 않는다.

산출물 (`--out-dir`, 기본 `reports/baseline-21d`):
  - `report.md`
  - `daily_quality.csv`
  - `keyword_summary.csv`
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import re
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from radar import feeds as feed_mod  # noqa: E402
from radar import quality, store  # noqa: E402
from radar.util import load_settings  # noqa: E402

WEEKDAYS_KO = ["월", "화", "수", "목", "금", "토", "일"]

DAILY_QUALITY_FIELDS = [
    "date",
    "weekday",
    "incomplete",
    "flags",
    "stories",
    "politics_dropped",
    "keywords_stored",
    "runs",
    "expected_feeds",
    "coverage",
    "stale_feed_runs",
    "max_gap_h",
    "articles_eq_1",
    "articles_ge_2",
    "articles_ge_3",
    "single_outlet_keywords",
    "health_feeds",
    "health_failed_feeds",
    "health_stale_feeds",
]

KEYWORD_SUMMARY_FIELDS = [
    "keyword",
    "n",
    "total_articles",
    "active_days",
    "first_seen",
    "last_seen",
    "span_days",
    "reappeared",
    "max_daily_articles",
    "max_daily_outlets",
    "single_outlet_days",
    "multi_outlet_days",
]


def _read_health(data_dir: Path, day: str) -> list[dict]:
    p = data_dir / "health" / f"{day}.csv"
    if not p.exists():
        return []
    with open(p, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _read_merge_log(data_dir: Path) -> list[dict]:
    p = data_dir / "aliases" / "merge_log.csv"
    if not p.exists():
        return []
    with open(p, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def validate_baseline(data_dir: Path, cfg: dict) -> tuple[list[dict], list[str], dict]:
    """첫 21일 완전 기준선 및 일별/health 파일 존재 여부를 검증한다."""
    days_csv = data_dir / "days.csv"
    if not days_csv.exists():
        raise FileNotFoundError(f"days.csv not found: {days_csv}")
    day_rows = quality.read_days(days_csv)
    base = quality.baseline_status(days_csv, cfg)
    if not base["ready"]:
        raise RuntimeError(
            f"21일 기준선 미달: 완전한 날 {base['complete_days']}/{base['required']}일"
        )
    required = int(base["required"])
    all_complete_days = [r["date"] for r in day_rows if str(r.get("incomplete", "")) in ("0", "")]
    complete_days = all_complete_days[:required]
    cutoff = complete_days[-1]
    scoped_day_rows = [r for r in day_rows if r["date"] <= cutoff]
    missing_daily = [d for d in complete_days if store.find_daily(data_dir, d) is None]
    missing_health = [d for d in complete_days if not (data_dir / "health" / f"{d}.csv").exists()]
    if missing_daily or missing_health:
        raise FileNotFoundError(
            f"완전한 날 파일 누락 — daily: {missing_daily}, health: {missing_health}"
        )
    scoped_base = {
        **base,
        "days_recorded": len(scoped_day_rows),
        "complete_days": len(complete_days),
        "last_day": cutoff,
    }
    return scoped_day_rows, complete_days, scoped_base


def _load_feed_pubs(feeds_path: Path) -> dict[str, str]:
    if not feeds_path.exists():
        return {}
    return {f.id: f.pub for f in feed_mod.load_feeds(feeds_path)}


def analyze_baseline(
    data_dir: Path,
    cfg: dict,
    feeds_path: Path,
    min_total_articles: int = 2,
) -> dict:
    """21일 완전 기준선 데이터를 읽기 전용으로 진단한다."""
    day_rows, complete_days, base = validate_baseline(data_dir, cfg)
    complete_set = set(complete_days)
    complete_idx = {d: i for i, d in enumerate(complete_days)}
    feed_pubs = _load_feed_pubs(feeds_path)

    # 1. 일별 품질 및 health 집계
    daily_quality_rows: list[dict] = []
    feed_agg: dict[str, dict] = {}
    feed_fail_days: dict[str, list[bool]] = collections.defaultdict(list)
    pub_agg: dict[str, dict] = {}

    # 2~4. 키워드/매체/지속성 집계
    daily_kw_stats: dict[str, dict] = {}
    ngram_totals: collections.Counter = collections.Counter()
    outlet_row_buckets: collections.Counter = collections.Counter()
    single_outlet_ge8_rows: list[tuple[str, str, int]] = []

    kw_info: dict[str, dict] = {}
    kw_day_articles: dict[str, dict[int, int]] = collections.defaultdict(dict)

    for day in complete_days:
        rows = store.read_daily(data_dir, day)
        eq1 = sum(1 for r in rows if r["articles"] == 1)
        ge2 = sum(1 for r in rows if r["articles"] >= 2)
        ge3 = sum(1 for r in rows if r["articles"] >= 3)
        so_rows = sum(1 for r in rows if r["outlets"] == 1)
        daily_kw_stats[day] = {
            "total": len(rows),
            "eq1": eq1,
            "ge2": ge2,
            "ge3": ge3,
            "single_outlet": so_rows,
        }
        d_idx = complete_idx[day]
        for r in rows:
            kw = r["keyword"]
            n = r["n"]
            arts = r["articles"]
            outs = r["outlets"]
            ngram_totals[n] += 1
            if outs == 1:
                outlet_row_buckets["1"] += 1
                if arts >= 8:
                    single_outlet_ge8_rows.append((day, kw, arts))
            elif outs <= 3:
                outlet_row_buckets["2-3"] += 1
            else:
                outlet_row_buckets["4+"] += 1

            info = kw_info.get(kw)
            if info is None:
                kw_info[kw] = {
                    "n": n,
                    "total_articles": arts,
                    "active_days": 1,
                    "first_idx": d_idx,
                    "last_idx": d_idx,
                    "first_seen": day,
                    "last_seen": day,
                    "max_daily_articles": arts,
                    "max_daily_outlets": outs,
                    "single_outlet_days": 1 if outs == 1 else 0,
                    "multi_outlet_days": 1 if outs >= 2 else 0,
                }
            else:
                info["total_articles"] += arts
                info["active_days"] += 1
                info["last_idx"] = d_idx
                info["last_seen"] = day
                if arts > info["max_daily_articles"]:
                    info["max_daily_articles"] = arts
                if outs > info["max_daily_outlets"]:
                    info["max_daily_outlets"] = outs
                if outs == 1:
                    info["single_outlet_days"] += 1
                else:
                    info["multi_outlet_days"] += 1
            kw_day_articles[kw][d_idx] = arts

    # 모든 기록된 날(31일)의 daily_quality.csv 생성
    for r in day_rows:
        day = r["date"]
        wd = WEEKDAYS_KO[dt.date.fromisoformat(day).weekday()]
        h_rows = _read_health(data_dir, day)
        failed_feeds = sum(1 for hr in h_rows if int(hr["ok_runs"]) < int(hr["runs"]))
        stale_feeds = sum(1 for hr in h_rows if int(hr["stale_runs"]) > 0)

        if day in complete_set:
            ks = daily_kw_stats[day]
            for hr in h_rows:
                fid = hr["feed_id"]
                runs = int(hr["runs"])
                ok = int(hr["ok_runs"])
                stale = int(hr["stale_runs"])
                items_new = int(hr["items_new"])
                fails = max(0, runs - ok)
                fa = feed_agg.setdefault(
                    fid,
                    {
                        "feed_id": fid,
                        "pub": feed_pubs.get(fid, fid.split("-")[0]),
                        "runs": 0,
                        "ok_runs": 0,
                        "fail_runs": 0,
                        "stale_runs": 0,
                        "items_new": 0,
                        "fail_days": 0,
                        "stale_days": 0,
                    },
                )
                fa["runs"] += runs
                fa["ok_runs"] += ok
                fa["fail_runs"] += fails
                fa["stale_runs"] += stale
                fa["items_new"] += items_new
                if fails > 0:
                    fa["fail_days"] += 1
                if stale > 0:
                    fa["stale_days"] += 1
                feed_fail_days[fid].append(fails > 0)

                pub = fa["pub"]
                pa = pub_agg.setdefault(
                    pub, {"pub": pub, "feeds": set(), "runs": 0, "ok_runs": 0, "fail_runs": 0, "stale_runs": 0}
                )
                pa["feeds"].add(fid)
                pa["runs"] += runs
                pa["ok_runs"] += ok
                pa["fail_runs"] += fails
                pa["stale_runs"] += stale
        else:
            d_rows = store.read_daily(data_dir, day)
            ks = {
                "total": len(d_rows),
                "eq1": sum(1 for x in d_rows if x["articles"] == 1),
                "ge2": sum(1 for x in d_rows if x["articles"] >= 2),
                "ge3": sum(1 for x in d_rows if x["articles"] >= 3),
                "single_outlet": sum(1 for x in d_rows if x["outlets"] == 1),
            }

        daily_quality_rows.append(
            {
                "date": day,
                "weekday": wd,
                "incomplete": r["incomplete"],
                "flags": r["flags"],
                "stories": r["stories"],
                "politics_dropped": r["politics_dropped"],
                "keywords_stored": r["keywords_stored"],
                "runs": r["runs"],
                "expected_feeds": r["expected_feeds"],
                "coverage": r["coverage"],
                "stale_feed_runs": r["stale_feed_runs"],
                "max_gap_h": r.get("max_gap_h", ""),
                "articles_eq_1": ks["eq1"],
                "articles_ge_2": ks["ge2"],
                "articles_ge_3": ks["ge3"],
                "single_outlet_keywords": ks["single_outlet"],
                "health_feeds": len(h_rows),
                "health_failed_feeds": failed_feeds,
                "health_stale_feeds": stale_feeds,
            }
        )

    # 최대 연속 실패일 계산
    for fid, fa in feed_agg.items():
        cur = mx = 0
        for failed in feed_fail_days[fid]:
            cur = cur + 1 if failed else 0
            if cur > mx:
                mx = cur
        fa["max_consecutive_fail_days"] = mx
        fa["fail_rate"] = (fa["fail_runs"] / fa["runs"]) if fa["runs"] else 0.0

    # 키워드 요약 계산 (전체 100% 통계 + keyword_summary.csv 필터링 행)
    all_kw_records: list[dict] = []
    keyword_summary_rows: list[dict] = []
    variant_groups: dict[str, list[tuple[str, int]]] = collections.defaultdict(list)

    for kw, info in kw_info.items():
        first_d = dt.date.fromisoformat(info["first_seen"])
        last_d = dt.date.fromisoformat(info["last_seen"])
        span_days = (last_d - first_d).days + 1
        # 완전한 날 기준 중간 공백 존재 여부 (첫 등장~마지막 등장 사이 완전일 수 > 활성일 수)
        reappeared = (info["last_idx"] - info["first_idx"] + 1) > info["active_days"]
        rec = {
            "keyword": kw,
            "n": info["n"],
            "total_articles": info["total_articles"],
            "active_days": info["active_days"],
            "first_seen": info["first_seen"],
            "last_seen": info["last_seen"],
            "span_days": span_days,
            "reappeared": int(reappeared),
            "max_daily_articles": info["max_daily_articles"],
            "max_daily_outlets": info["max_daily_outlets"],
            "single_outlet_days": info["single_outlet_days"],
            "multi_outlet_days": info["multi_outlet_days"],
        }
        all_kw_records.append(rec)
        if info["total_articles"] >= min_total_articles:
            keyword_summary_rows.append(rec)

        norm_key = re.sub(r"\s+", "", kw).casefold()
        variant_groups[norm_key].append((kw, info["total_articles"]))

    keyword_summary_rows.sort(key=lambda x: (-x["total_articles"], -x["active_days"], x["keyword"]))
    collision_groups = [
        sorted(v, key=lambda t: (-t[1], t[0]))
        for v in variant_groups.values()
        if len(v) > 1
    ]
    collision_groups.sort(key=lambda g: -sum(t[1] for t in g))

    # 5. 탐색적 급증 검토 (production 급증 탐지 미구현 상태에서의 읽기 전용 기초 분포 확인)
    # 완전일 인덱스 >= 7 인 날(앞선 완전일 7일 이상 존재)에 대해 직전 완전일 중앙값 대비 탐색
    exploratory_events: list[dict] = []
    n_complete = len(complete_days)
    for d_idx in range(7, n_complete):
        day = complete_days[d_idx]
        for r in store.read_daily(data_dir, day):
            arts = r["articles"]
            if arts < 5:
                continue
            kw = r["keyword"]
            day_map = kw_day_articles[kw]
            prior = [day_map.get(p, 0) for p in range(d_idx)]
            med = statistics.median(prior)
            if med == 0 or arts >= 3 * med:
                later_ge2 = any(day_map.get(q, 0) >= 2 for q in range(d_idx + 1, n_complete))
                exploratory_events.append(
                    {
                        "date": day,
                        "keyword": kw,
                        "articles": arts,
                        "outlets": r["outlets"],
                        "prior_median": med,
                        "later_ge2": later_ge2,
                    }
                )

    merge_log = [m for m in _read_merge_log(data_dir) if m.get("date", "") <= complete_days[-1]]
    return {
        "base": base,
        "day_rows": day_rows,
        "complete_days": complete_days,
        "daily_quality_rows": daily_quality_rows,
        "feed_agg": sorted(feed_agg.values(), key=lambda x: (-x["fail_runs"], -x["stale_runs"], x["feed_id"])),
        "pub_agg": sorted(pub_agg.values(), key=lambda x: (-x["fail_runs"], x["pub"])),
        "all_kw_records": all_kw_records,
        "keyword_summary_rows": keyword_summary_rows,
        "min_total_articles": min_total_articles,
        "ngram_totals": ngram_totals,
        "outlet_row_buckets": outlet_row_buckets,
        "single_outlet_ge8_rows": sorted(single_outlet_ge8_rows, key=lambda x: (-x[2], x[0], x[1])),
        "collision_groups": collision_groups,
        "merge_log": merge_log,
        "exploratory_events": sorted(exploratory_events, key=lambda x: (-x["articles"], x["date"], x["keyword"])),
    }


def build_report(res: dict) -> str:
    """진단 결과를 Markdown 보고서로 정리한다."""
    base = res["base"]
    complete_days = res["complete_days"]
    dq = res["daily_quality_rows"]
    comp_dq = [r for r in dq if r["date"] in set(complete_days)]
    incomp_dq = [r for r in dq if str(r.get("incomplete", "")) not in ("0", "")]

    stories_comp = [int(r["stories"]) for r in comp_dq]
    kw_comp = [int(r["keywords_stored"]) for r in comp_dq]
    cov_comp = [float(r["coverage"]) for r in comp_dq]
    weekday_stories = [int(r["stories"]) for r in comp_dq if r["weekday"] not in ("토", "일")]
    weekend_stories = [int(r["stories"]) for r in comp_dq if r["weekday"] in ("토", "일")]

    all_kw = res["all_kw_records"]
    total_unique = len(all_kw)
    tot_eq1 = sum(1 for k in all_kw if k["total_articles"] == 1)
    tot_ge2 = sum(1 for k in all_kw if k["total_articles"] >= 2)
    tot_ge3 = sum(1 for k in all_kw if k["total_articles"] >= 3)

    row_total = sum(int(r["keywords_stored"]) for r in comp_dq)
    row_eq1 = sum(int(r["articles_eq_1"]) for r in comp_dq)
    row_ge2 = sum(int(r["articles_ge_2"]) for r in comp_dq)
    row_ge3 = sum(int(r["articles_ge_3"]) for r in comp_dq)

    out_b = res["outlet_row_buckets"]
    kw_only_1_outlet = sum(1 for k in all_kw if k["max_daily_outlets"] == 1)
    kw_multi_outlet = sum(1 for k in all_kw if k["max_daily_outlets"] >= 2)
    kw_ge5_outlets = sum(1 for k in all_kw if k["max_daily_outlets"] >= 5)

    active_1 = sum(1 for k in all_kw if k["active_days"] == 1)
    active_2_3 = sum(1 for k in all_kw if 2 <= k["active_days"] <= 3)
    active_4_7 = sum(1 for k in all_kw if 4 <= k["active_days"] <= 7)
    active_8_14 = sum(1 for k in all_kw if 8 <= k["active_days"] <= 14)
    active_15_21 = sum(1 for k in all_kw if k["active_days"] >= 15)
    reappeared_kws = [k for k in all_kw if k["reappeared"] == 1]

    exp_ev = res["exploratory_events"]
    exp_unique_kw = len({e["keyword"] for e in exp_ev})
    exp_med0 = sum(1 for e in exp_ev if e["prior_median"] == 0)
    exp_med_gt0 = len(exp_ev) - exp_med0
    exp_single = sum(1 for e in exp_ev if e["outlets"] == 1)
    exp_later = sum(1 for e in exp_ev if e["later_ge2"])
    exp_last_day_n = sum(1 for e in exp_ev if e["date"] == complete_days[-1])
    exp_non_last_n = len(exp_ev) - exp_last_day_n
    exp_non_last_later = sum(1 for e in exp_ev if e["date"] != complete_days[-1] and e["later_ge2"])
    exp_by_day = collections.Counter(e["date"] for e in exp_ev)
    calendar_span = (dt.date.fromisoformat(complete_days[-1]) - dt.date.fromisoformat(complete_days[0])).days + 1
    incomp_vol_days = [r["date"] for r in incomp_dq if "volume_low" in r.get("flags", "")]

    top_freq = sorted(all_kw, key=lambda x: (-x["total_articles"], -x["active_days"], x["keyword"]))[:15]
    top_multi_out = sorted(
        all_kw, key=lambda x: (-x["multi_outlet_days"], -x["max_daily_outlets"], -x["total_articles"])
    )[:15]
    top_reapp = sorted(
        reappeared_kws, key=lambda x: (-x["total_articles"], -x["span_days"], x["keyword"])
    )[:15]

    lines = [
        "# 첫 21일 기준선 데이터 진단 보고서",
        "",
        f"- 진단 기준: `data/days.csv` (전체 기록 `{base['days_recorded']}`일 중 완전한 날 `{base['complete_days']}/{base['required']}`일)",
        f"- 완전 기준선 기간: `{complete_days[0]}` ~ `{complete_days[-1]}` (달력 `{calendar_span}`일 중 불완전한 날을 제외한 `{len(complete_days)}`개 완전 수집일; 연속 달력 21일이 아님)",
        "- 실행 방식: 수집 파이프라인과 분리된 읽기 전용 진단 (`data/`·알고리즘·임계값 무변경)",
        f"- `keyword_summary.csv` 수록 기준: 누적 기사 수 `>= {res['min_total_articles']}`건 ({len(res['keyword_summary_rows']):,} / {total_unique:,}개 키워드; 본 보고서 통계는 전체 {total_unique:,}개 기준)",
        "",
        "## 1. 수집 데이터 신뢰성",
        "",
        f"- **완전한 날 {len(complete_days)}일**: 평균 기사 수 `{statistics.mean(stories_comp):.1f}`건 (중앙값 `{statistics.median(stories_comp):.0f}`, 범위 `{min(stories_comp):,}~{max(stories_comp):,}`), 평균 수집률 `{statistics.mean(cov_comp):.3f}` (최소 `{min(cov_comp):.3f}`).",
        f"- **요일 편차**: 완전한 평일({len(weekday_stories)}일) 평균 `{statistics.mean(weekday_stories):.1f}`건 vs 완전한 주말({len(weekend_stories)}일) 평균 `{statistics.mean(weekend_stories):.1f}`건.",
        f"- **불완전한 날({len(incomp_dq)}일) 내역** (이 중 `volume_low` 주말 {len(incomp_vol_days)}일은 수집 장애가 아니라 직전 최대 7개 완전일 중앙값의 `0.5`배 미만 기사량 감소로 제외됨):",
    ]
    for r in incomp_dq:
        lines.append(f"  - `{r['date']}` ({r['weekday']}): 기사 `{r['stories']}`건, 수집률 `{r['coverage']}`, 플래그 `{r['flags']}`")

    lines += [
        "",
        "### 피드·매체별 장애 빈도 (완전한 21일 합산)",
        "",
        "| feed_id | 매체 | 실행 | 성공 | 실패 | 실패율 | 실패일 | 최대연속실패일 | 정지의심(stale) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for fa in res["feed_agg"][:15]:
        lines.append(
            f"| `{fa['feed_id']}` | `{fa['pub']}` | {fa['runs']} | {fa['ok_runs']} | {fa['fail_runs']} | "
            f"{fa['fail_rate']*100:.1f}% | {fa['fail_days']} | {fa['max_consecutive_fail_days']} | {fa['stale_runs']} |"
        )

    lines += [
        "",
        "## 2. 키워드 품질 및 기사 수 분포",
        "",
        f"- **일별 키워드-행 합계(21일)**: 총 `{row_total:,}`행 — 기사 1건 `{row_eq1:,}` (`{row_eq1/row_total*100:.1f}%`), 2건 이상 `{row_ge2:,}` (`{row_ge2/row_total*100:.1f}%`), 3건 이상 `{row_ge3:,}` (`{row_ge3/row_total*100:.1f}%`).",
        f"- **고유 키워드(21일 통합)**: 총 `{total_unique:,}`개 — 누적 1건 `{tot_eq1:,}` (`{tot_eq1/total_unique*100:.1f}%`), 2건 이상 `{tot_ge2:,}` (`{tot_ge2/total_unique*100:.1f}%`), 3건 이상 `{tot_ge3:,}` (`{tot_ge3/total_unique*100:.1f}%`).",
        f"- **n-gram 분포(키워드-행 기준)**: 1어절 `{res['ngram_totals'][1]:,}`, 2어절 `{res['ngram_totals'][2]:,}`, 3어절 `{res['ngram_totals'][3]:,}`.",
        f"- **기존 별칭 병합 로그(`merge_log.csv`)**: 누적 `{len(res['merge_log']):,}`건 기록.",
        f"- **미병합 공백·대소문자 표기 충돌 후보**: `{len(res['collision_groups']):,}`개 그룹 발견.",
        "",
        "### 최다 빈도 상위 키워드 (노이즈·일반어 점검 후보)",
        "",
        "| 키워드 | n | 누적기사 | 활성일 | 최대일일매체 |",
        "|---|---:|---:|---:|---:|",
    ]
    for k in top_freq:
        lines.append(
            f"| `{k['keyword']}` | {k['n']} | {k['total_articles']} | {k['active_days']} | {k['max_daily_outlets']} |"
        )

    if res["collision_groups"]:
        lines += ["", "### 표기 충돌 후보 상위 예시 (자동 수정 안 함)", ""]
        for g in res["collision_groups"][:10]:
            joined = ", ".join(f"`{kw}`({cnt})" for kw, cnt in g[:4])
            lines.append(f"- {joined}")

    lines += [
        "",
        "## 3. 매체 편중과 매체 다양성",
        "",
        f"- **키워드-행 기준 매체 수 분포**: 1개 매체 `{out_b['1']:,}` (`{out_b['1']/row_total*100:.1f}%`), 2~3개 매체 `{out_b['2-3']:,}` (`{out_b['2-3']/row_total*100:.1f}%`), 4개 이상 `{out_b['4+']:,}` (`{out_b['4+']/row_total*100:.1f}%`).",
        f"- **고유 키워드 기준 (일별 최대 등장 매체 수 `max_daily_outlets` 기준, 전체 기간 누적 고유 매체 수 아님)**: 최대 1개 매체만 등장 `{kw_only_1_outlet:,}` (`{kw_only_1_outlet/total_unique*100:.1f}%`), 하루 2개 이상 매체 동시 등장 `{kw_multi_outlet:,}` (`{kw_multi_outlet/total_unique*100:.1f}%`), 하루 5개 이상 매체 동시 등장 `{kw_ge5_outlets:,}`.",
        f"- **단일 매체 집중 고빈도 사례(`outlets == 1` & 일일 `articles >= 8`)**: `{len(res['single_outlet_ge8_rows']):,}`건.",
        "",
        "### 다매체 공통 등장 상위 키워드",
        "",
        "| 키워드 | 다매체일수 | 최대매체수 | 누적기사 | 활성일 |",
        "|---|---:|---:|---:|---:|",
    ]
    for k in top_multi_out:
        lines.append(
            f"| `{k['keyword']}` | {k['multi_outlet_days']} | {k['max_daily_outlets']} | {k['total_articles']} | {k['active_days']} |"
        )

    lines += [
        "",
        "## 4. 키워드 지속성과 재등장",
        "",
        f"- **활성 일수 분포(전체 {total_unique:,}개)**: 1일 `{active_1:,}` (`{active_1/total_unique*100:.1f}%`), 2~3일 `{active_2_3:,}` (`{active_2_3/total_unique*100:.1f}%`), 4~7일 `{active_4_7:,}`, 8~14일 `{active_8_14:,}`, 15~21일 `{active_15_21:,}`.",
        f"- **재등장 키워드(첫~마지막 등장 사이 완전일 공백 후 재등장)**: `{len(reappeared_kws):,}`개 (`{len(reappeared_kws)/total_unique*100:.1f}%`).",
        "",
        "### 재등장 주요 사례 (누적 기사 순)",
        "",
        "| 키워드 | 최초등장 | 최종등장 | 기간(일) | 활성일 | 누적기사 |",
        "|---|---|---|---:|---:|---:|",
    ]
    for k in top_reapp:
        lines.append(
            f"| `{k['keyword']}` | {k['first_seen']} | {k['last_seen']} | {k['span_days']} | {k['active_days']} | {k['total_articles']} |"
        )

    lines += [
        "",
        "## 5. 기존 급증 탐지 결과의 기초 검토",
        "",
        "- **현재 구현 상태**: 프로덕션 급증 탐지 알고리즘은 `radar/`에 아직 구현되어 있지 않으며(`README.md`·`docs/PROJECT_PLAN.md` 확인), 본 진단에서도 알고리즘·임계값을 추가하거나 확정하지 않는다. 아래 수치는 **프로덕션 알고리즘의 성능·정확도 검증 결과가 아니다.**",
        f"- **탐색용 읽기 전용 기준(미확정)**: 앞선 완전한 날이 7일 이상 쌓인 날짜(`{complete_days[7]}`~`{complete_days[-1]}`, `{max(0, len(complete_days)-7)}`개 완전일)에서, 해당 키워드의 앞선 모든 완전일(미등장일 `0` 포함) 기사 수 중앙값(`prior_median`) 대비 당일 `articles >= 5` AND (`prior_median == 0` OR `articles >= 3 × prior_median`)인 `(날짜, 키워드)` 이벤트를 탐색했다.",
        f"- **탐색 결과 요약**: 총 `{len(exp_ev):,}`건 이벤트 (고유 키워드 `{exp_unique_kw:,}`개, 일평균 `{len(exp_ev)/max(1, len(complete_days)-7):.1f}`건, 일별 범위 `{min(exp_by_day.values()) if exp_by_day else 0}~{max(exp_by_day.values()) if exp_by_day else 0}`건).",
        f"  - 조건별 구성: `prior_median == 0` 조건 `{exp_med0:,}`건 (`{(exp_med0/len(exp_ev)*100) if exp_ev else 0:.1f}%`), `prior_median > 0` & `>= 3배` 조건 `{exp_med_gt0:,}`건 (`{(exp_med_gt0/len(exp_ev)*100) if exp_ev else 0:.1f}%`).",
        f"  - 단일 매체(`outlets == 1`) 비중: `{exp_single}/{len(exp_ev)}` (`{(exp_single/len(exp_ev)*100) if exp_ev else 0:.1f}%`).",
        f"  - 이후 완전일에서 기사 2건 이상 재확인 비율(지속 관심 vs 단발 급증 구분 참고): `{exp_later}/{len(exp_ev)}` (`{(exp_later/len(exp_ev)*100) if exp_ev else 0:.1f}%`). 단, 마지막 완전일(`{complete_days[-1]}`) 이벤트 `{exp_last_day_n:,}`건은 후속 완전일이 없어 우측 절단(모두 미확인)되며, 이를 제외한 앞선 완전일 기준 재확인 비율은 `{exp_non_last_later}/{exp_non_last_n}` (`{(exp_non_last_later/exp_non_last_n*100) if exp_non_last_n else 0:.1f}%`)이다.",
        "",
        "### 탐색 급증 후보 상위 예시 (참고용, 미확정)",
        "",
        "| 날짜 | 키워드 | 기사 | 매체 | 직전중앙값 | 이후2건+지속 |",
        "|---|---|---:|---:|---:|---|",
    ]
    for e in exp_ev[:15]:
        lines.append(
            f"| {e['date']} | `{e['keyword']}` | {e['articles']} | {e['outlets']} | {e['prior_median']:.1f} | "
            f"{'예' if e['later_ge2'] else '아니오'} |"
        )

    lines += [
        "",
        "## 6. 데이터 한계 및 개선 권고 (실행 전 승인 필요)",
        "",
        "### 데이터 한계",
        "1. **주말 제외 및 해석 편향**: 토요일·일요일 기사량 감소로 주말 날짜(" + (", ".join(f"`{d}`" for d in incomp_vol_days) if incomp_vol_days else "해당 없음") + ")가 수집 장애가 아님에도 `volume_low`로 제외되어 평일 중심의 21개 완전 수집일 기준선이 형성되었다. 이로 인해 주말 소비·여가·연예 이슈의 `active_days`와 `outlets`가 실제보다 과소 측정될 수 있으며, `span_days`는 달력일(최대 " + str(calendar_span) + "일), `active_days`·`reappeared`는 완전 수집일(21일) 기준이므로 두 축을 구분해 해석해야 한다.",
        "2. 전체 고유 키워드의 약 78%가 누적 1건 단발 키워드이며, 헤드라인 원문 미저장 설계상 단일 건 키워드의 문맥 검증에는 한계가 있다.",
        "3. `2026-10-30`~`2026-11-03` 초기 5일은 수집 안정화 전이라 기준선에서 제외되었고, 21일은 계절성·장기 수명 판단에는 부족한 초기 구간이다.",
        "",
        "### 개선 권고 (승인 후 별도 작업으로 검토)",
        "1. **주말 `volume_low` 판정 분리 검토**: 평일·주말(또는 요일별) 기사량 분포를 반영할지 별도 검토 후 결정한다.",
        "2. **반복 실패 피드 점검**: 위 실패율 상위 피드의 응답 형식·타임아웃·URL 변경 여부를 수동 점검(`probe_feeds.py` / `audit_feeds.py`)한다.",
        "3. **단일 매체·일반어 노이즈 분리**: 향후 급증 탐지 설계 시 `outlets >= 2` 조건 또는 단일 매체 감쇠, 표기 충돌/일반어 불용어 보강을 검토한다.",
        "",
    ]
    return "\n".join(lines)


def _write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def main() -> int:
    ap = argparse.ArgumentParser(description="21일 완전 기준선 데이터 진단 (읽기 전용)")
    ap.add_argument("--data-dir", default=str(ROOT / "data"))
    ap.add_argument("--config", default=str(ROOT / "config" / "settings.yaml"))
    ap.add_argument("--feeds", default=str(ROOT / "config" / "feeds.yaml"))
    ap.add_argument("--out-dir", default=str(ROOT / "reports" / "baseline-21d"))
    ap.add_argument("--min-total-articles", type=int, default=2)
    args = ap.parse_args()

    cfg = load_settings(args.config)
    data_dir = Path(args.data_dir)
    out_dir = Path(args.out_dir)

    try:
        res = analyze_baseline(
            data_dir=data_dir,
            cfg=cfg,
            feeds_path=Path(args.feeds),
            min_total_articles=args.min_total_articles,
        )
    except (FileNotFoundError, RuntimeError) as exc:
        print(f"[진단 중단] {exc}", file=sys.stderr)
        return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(out_dir / "daily_quality.csv", DAILY_QUALITY_FIELDS, res["daily_quality_rows"])
    _write_csv(out_dir / "keyword_summary.csv", KEYWORD_SUMMARY_FIELDS, res["keyword_summary_rows"])
    (out_dir / "report.md").write_text(build_report(res), encoding="utf-8")

    print(
        f"[진단 완료] 완전 기준선 {len(res['complete_days'])}일 "
        f"({res['complete_days'][0]} ~ {res['complete_days'][-1]}), "
        f"고유 키워드 {len(res['all_kw_records']):,}개 -> {out_dir}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
