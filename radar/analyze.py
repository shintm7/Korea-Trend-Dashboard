"""읽기 전용 일별·주별 집계 및 신규 키워드·급증 후보 분석 모듈.

원본 수집 데이터(data/)를 변경하거나 재처리하지 않으며,
display.py 의 화면 표시 보정과 pipeline.py 의 수집·확정 로직으로부터 독립적이다.
"""
from __future__ import annotations

import collections
import copy
import datetime as dt
import statistics
from pathlib import Path

from . import alias, quality, store
from .util import load_settings

DEFAULT_MIN_ARTICLES = 5
DEFAULT_NEW_MIN_ARTICLES = 2
DEFAULT_MIN_OUTLETS = 2
DEFAULT_MIN_RATIO: float | None = None
DEFAULT_MIN_ABS_INCREASE: float | None = None
DEFAULT_LIMIT = 50
DEFAULT_ISO_WEEK_MIN_COMPLETE = 3
DEFAULT_TOP_N = 20


def analysis_notes(
    min_articles: int = DEFAULT_MIN_ARTICLES,
    min_outlets: int = DEFAULT_MIN_OUTLETS,
) -> dict[str, str]:
    """분석 결과 해석 시 반드시 함께 확인할 기준 설명을 돌려준다."""
    return {
        "recent_3d": "recent_3d 는 최근 3개 완전 수집일 기준이며 달력상 연속 3일이라는 보장은 없습니다.",
        "stories_vs_articles_sum": (
            "stories(중복 제거된 기사 수)와 articles_sum(키워드별 기사 등장 횟수 합)은 서로 다른 지표입니다."
        ),
        "exploratory_defaults": (
            f"min_articles={min_articles}, min_outlets={min_outlets} 는 초기 탐색용 기본값이며 "
            "공식 트렌드 판정 기준이 아닙니다. alias_map 적용 시 outlets 는 최댓값(하한)입니다."
        ),
        "first_seen_complete_only": (
            "new_keywords 의 최초 등장일(first_seen)은 완전 수집일만 기준으로 산출하므로, "
            "불완전일(예: 주말 volume_low)에 처음 등장한 키워드는 다음 완전 수집일에 신규로 보고될 수 있습니다."
        ),
    }


def _validate_day(day: str) -> str:
    if not isinstance(day, str) or len(day) != 10:
        raise ValueError(f"Invalid date format (expected YYYY-MM-DD): {day!r}")
    try:
        dt.date.fromisoformat(day)
    except ValueError as exc:
        raise ValueError(f"Invalid date format (expected YYYY-MM-DD): {day!r}") from exc
    return day


def _sort_rows(rows: list[dict]) -> list[dict]:
    return sorted((dict(r) for r in rows), key=lambda r: (-r["articles"], -r["outlets"], r["keyword"]))


def _is_complete(row: dict) -> bool:
    return str(row.get("incomplete", "")) in ("0", "")


def _split_flags(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [f for f in str(raw).split("|") if f]


def load_complete_series(
    data_dir: str | Path,
    cfg: dict | None = None,
    apply_aliases: bool = True,
) -> dict:
    """완전 수집일(incomplete=0)만 모아 읽기 시점 alias_map 을 적용한 시계열을 만든다."""
    data_dir = Path(data_dir)
    cfg = cfg or load_settings()
    day_rows = sorted(quality.read_days(data_dir / "days.csv"), key=lambda r: r["date"])
    day_by_date = {r["date"]: r for r in day_rows}
    complete_days = [r["date"] for r in day_rows if _is_complete(r)]
    latest_recorded_day = day_rows[-1]["date"] if day_rows else None

    alias_map = alias.load_json(data_dir / "aliases" / "alias_map.json") if apply_aliases else {}

    daily_raw_rows: dict[str, list[dict]] = {}
    daily_rows: dict[str, list[dict]] = {}
    kw_series: dict[str, dict[str, tuple[int, int]]] = collections.defaultdict(dict)
    first_seen: dict[str, str] = {}

    for day in complete_days:
        raw_rows = store.read_daily(data_dir, day, min_articles=1)
        rows = alias.apply_alias_map(raw_rows, alias_map) if apply_aliases else _sort_rows(raw_rows)
        daily_raw_rows[day] = raw_rows
        daily_rows[day] = rows
        for r in rows:
            kw = r["keyword"]
            kw_series[kw][day] = (r["articles"], r["outlets"])
            first_seen.setdefault(kw, day)

    return {
        "data_dir": data_dir,
        "cfg": cfg,
        "apply_aliases": apply_aliases,
        "alias_map": alias_map,
        "day_rows": day_rows,
        "day_by_date": day_by_date,
        "complete_days": complete_days,
        "complete_set": set(complete_days),
        "latest_recorded_day": latest_recorded_day,
        "daily_raw_rows": daily_raw_rows,
        "daily_rows": daily_rows,
        "kw_series": dict(kw_series),
        "first_seen": first_seen,
    }


def _read_day_rows_readonly(series: dict, day: str) -> tuple[list[dict], list[dict]]:
    if day in series["daily_rows"]:
        return series["daily_raw_rows"][day], series["daily_rows"][day]
    raw_rows = store.read_daily(series["data_dir"], day, min_articles=1)
    if series["apply_aliases"]:
        rows = alias.apply_alias_map(raw_rows, series["alias_map"])
    else:
        rows = _sort_rows(raw_rows)
    return raw_rows, rows


def build_daily_summary(series: dict, target_day: str, top_n: int = DEFAULT_TOP_N) -> dict:
    """대상일의 days.csv 메타와 일별 키워드 집계 요약을 만든다."""
    _validate_day(target_day)
    day_meta = series["day_by_date"].get(target_day, {})
    raw_rows, rows = _read_day_rows_readonly(series, target_day)
    raw_articles_sum = sum(r["articles"] for r in raw_rows)
    articles_sum = sum(r["articles"] for r in rows)
    return {
        "date": target_day,
        "stories": int(day_meta["stories"]) if day_meta.get("stories") not in (None, "") else 0,
        "politics_dropped": int(day_meta["politics_dropped"]) if day_meta.get("politics_dropped") not in (None, "") else 0,
        "runs": int(day_meta["runs"]) if day_meta.get("runs") not in (None, "") else 0,
        "coverage": float(day_meta["coverage"]) if day_meta.get("coverage") not in (None, "") else 0.0,
        "max_gap_h": float(day_meta["max_gap_h"]) if day_meta.get("max_gap_h") not in (None, "") else None,
        "incomplete": not _is_complete(day_meta) if day_meta else True,
        "flags": _split_flags(day_meta.get("flags")),
        "raw_keyword_count": len(raw_rows),
        "keyword_count": len(rows),
        "raw_articles_sum": raw_articles_sum,
        "articles_sum": articles_sum,
        "keywords_ge_2": sum(1 for r in rows if r["articles"] >= 2),
        "keywords_ge_5": sum(1 for r in rows if r["articles"] >= 5),
        "multi_outlet_keywords": sum(1 for r in rows if r["outlets"] >= 2),
        "single_outlet_keywords": sum(1 for r in rows if r["outlets"] == 1),
        "top_keywords": [dict(r) for r in rows[:top_n]],
    }


def aggregate_weekly(
    series: dict,
    iso_week_min_complete: int = DEFAULT_ISO_WEEK_MIN_COMPLETE,
    top_n: int = DEFAULT_TOP_N,
) -> list[dict]:
    """완전 수집일만 사용해 ISO 주차별 집계를 만든다.

    week_status:
      - "in_progress": 해당 ISO 주의 일요일(week_end)이 latest_recorded_day 보다 뒤인 경우
      - "low_complete_days": 주간 기간이 종료됐으나 완전 수집일이 iso_week_min_complete 미만인 경우
      - "normal": 주간 기간이 종료됐고 완전 수집일이 iso_week_min_complete 이상인 경우
    """
    latest = series["latest_recorded_day"]
    buckets: dict[str, dict] = {}

    for day_row in series["day_rows"]:
        day = day_row["date"]
        d = dt.date.fromisoformat(day)
        iso_year, iso_week, _ = d.isocalendar()
        week_key = f"{iso_year}-W{iso_week:02d}"
        week_start = dt.date.fromisocalendar(iso_year, iso_week, 1).isoformat()
        week_end = dt.date.fromisocalendar(iso_year, iso_week, 7).isoformat()

        b = buckets.setdefault(
            week_key,
            {
                "week": week_key,
                "week_start": week_start,
                "week_end": week_end,
                "recorded_days": 0,
                "complete_days": 0,
                "incomplete_days": 0,
                "kw_agg": {},
            },
        )
        b["recorded_days"] += 1
        if _is_complete(day_row):
            b["complete_days"] += 1
            for r in series["daily_rows"].get(day, []):
                kw = r["keyword"]
                cur = b["kw_agg"].get(kw)
                if cur is None:
                    b["kw_agg"][kw] = {
                        "keyword": kw,
                        "articles_sum": r["articles"],
                        "max_daily_outlets": r["outlets"],
                        "active_days_in_week": 1,
                    }
                else:
                    cur["articles_sum"] += r["articles"]
                    cur["max_daily_outlets"] = max(cur["max_daily_outlets"], r["outlets"])
                    cur["active_days_in_week"] += 1
        else:
            b["incomplete_days"] += 1

    out: list[dict] = []
    for week_key in sorted(buckets):
        b = buckets[week_key]
        c_days = b["complete_days"]
        if latest is not None and b["week_end"] > latest:
            status = "in_progress"
        elif c_days < iso_week_min_complete:
            status = "low_complete_days"
        else:
            status = "normal"

        kws = []
        if c_days > 0:
            for item in b["kw_agg"].values():
                kws.append(
                    {
                        "keyword": item["keyword"],
                        "articles_sum": item["articles_sum"],
                        "articles_avg_per_complete_day": round(item["articles_sum"] / c_days, 2),
                        "max_daily_outlets": item["max_daily_outlets"],
                        "active_days_in_week": item["active_days_in_week"],
                    }
                )
            kws.sort(key=lambda x: (-x["articles_sum"], -x["max_daily_outlets"], x["keyword"]))

        out.append(
            {
                "week": b["week"],
                "week_start": b["week_start"],
                "week_end": b["week_end"],
                "recorded_days": b["recorded_days"],
                "complete_days": c_days,
                "incomplete_days": b["incomplete_days"],
                "week_status": status,
                "top_keywords": kws[:top_n],
            }
        )
    return out


def find_new_keywords(
    series: dict,
    target_day: str,
    new_min_articles: int = DEFAULT_NEW_MIN_ARTICLES,
    min_outlets: int = DEFAULT_MIN_OUTLETS,
    limit: int = DEFAULT_LIMIT,
) -> dict:
    """대상일에 최초 등장하고 다매체 조건을 만족하는 키워드를 찾는다."""
    _validate_day(target_day)
    complete_days = series["complete_days"]
    if not complete_days or target_day not in series["complete_set"]:
        return {"status": "target_not_complete", "items": []}
    if target_day == complete_days[0]:
        return {"status": "initial_day_unverified", "items": []}

    first_seen = series["first_seen"]
    items = [
        {
            "keyword": r["keyword"],
            "n": r["n"],
            "articles": r["articles"],
            "outlets": r["outlets"],
            "first_seen": target_day,
        }
        for r in series["daily_rows"].get(target_day, [])
        if first_seen.get(r["keyword"]) == target_day
        and r["articles"] >= new_min_articles
        and r["outlets"] >= min_outlets
    ]
    items.sort(key=lambda x: (-x["articles"], -x["outlets"], x["keyword"]))
    return {"status": "ok", "items": items[:limit]}


def _emerging_sort_key(candidate: dict) -> tuple[int, int, str]:
    return (-int(candidate["articles"]), -int(candidate["outlets"]), str(candidate["keyword"]))


def group_emerging_candidates(candidates: list[dict]) -> list[dict]:
    """신규 출현형 후보를 공백 기준 토큰 완전 포함 관계로 결정적 읽기 전용 그룹핑한다.

    입력 리스트와 내부 dict 를 변경하지 않으며, 그룹 합산 통계나 추정 통계를 만들지 않는다.
    """
    if not candidates:
        return []

    ordered = sorted((copy.deepcopy(c) for c in candidates), key=_emerging_sort_key)
    groups: list[tuple[frozenset[str], list[dict]]] = []

    for cand in ordered:
        tokens = frozenset(str(cand.get("keyword", "")).split())
        if not tokens:
            groups.append((frozenset(), [cand]))
            continue

        matched_members: list[dict] | None = None
        for rep_tokens, members in groups:
            if not rep_tokens:
                continue
            if tokens <= rep_tokens or rep_tokens <= tokens:
                matched_members = members
                break

        if matched_members is not None:
            matched_members.append(cand)
        else:
            groups.append((tokens, [cand]))

    result: list[dict] = []
    for _, members in groups:
        members.sort(key=_emerging_sort_key)
        rep = copy.deepcopy(members[0])
        result.append(
            {
                "representative_keyword": rep["keyword"],
                "representative": rep,
                "member_count": len(members),
                "members": members,
            }
        )
    return result


def find_surge_candidates(
    series: dict,
    target_day: str,
    cfg: dict | None = None,
    *,
    min_articles: int = DEFAULT_MIN_ARTICLES,
    min_outlets: int = DEFAULT_MIN_OUTLETS,
    min_ratio: float | None = DEFAULT_MIN_RATIO,
    min_abs_increase: float | None = DEFAULT_MIN_ABS_INCREASE,
    limit: int | None = DEFAULT_LIMIT,
) -> dict:
    """21일 완전 수집일 기준선을 바탕으로 일반 급증 후보와 신규 출현형 후보를 분리 탐색한다."""
    _validate_day(target_day)
    cfg = cfg or series["cfg"]
    need = int(cfg["baseline_days_required"])
    complete_days = series["complete_days"]

    if target_day not in series["complete_set"]:
        prior_complete = [d for d in complete_days if d < target_day]
        return {
            "ready": False,
            "target_incomplete": True,
            "baseline_days": prior_complete[-need:],
            "surge_candidates": [],
            "emerging_candidates": [],
        }

    idx = complete_days.index(target_day)
    if idx < need:
        return {
            "ready": False,
            "target_incomplete": False,
            "baseline_days": complete_days[:idx],
            "surge_candidates": [],
            "emerging_candidates": [],
        }

    baseline_days = complete_days[idx - need : idx]
    recent_3d_days = complete_days[max(0, idx - 2) : idx + 1]
    kw_series = series["kw_series"]

    surge_candidates: list[dict] = []
    emerging_candidates: list[dict] = []

    for r in series["daily_rows"].get(target_day, []):
        arts = r["articles"]
        outs = r["outlets"]
        if arts < min_articles or outs < min_outlets:
            continue
        kw = r["keyword"]
        kmap = kw_series.get(kw, {})
        prior = [kmap.get(d, (0, 0))[0] for d in baseline_days]
        med = float(statistics.median(prior))
        mean = round(statistics.fmean(prior), 2)
        active = sum(1 for v in prior if v > 0)
        abs_inc = round(arts - med, 2)

        if min_abs_increase is not None and abs_inc < min_abs_increase:
            continue

        recent_3d = [
            {"date": d, "articles": kmap.get(d, (0, 0))[0], "outlets": kmap.get(d, (0, 0))[1]}
            for d in recent_3d_days
        ]

        if med > 0:
            if arts <= med:
                continue
            ratio = round(arts / med, 2)
            if min_ratio is not None and ratio < min_ratio:
                continue
            surge_candidates.append(
                {
                    "keyword": kw,
                    "n": r["n"],
                    "articles": arts,
                    "outlets": outs,
                    "baseline_median": med,
                    "baseline_mean": mean,
                    "baseline_active_days": active,
                    "abs_increase": abs_inc,
                    "ratio": ratio,
                    "recent_3d": recent_3d,
                }
            )
        else:
            # baseline_median == 0 인 신규 출현형 후보: 임의 스무딩이나 min_ratio 를 적용하지 않는다
            emerging_candidates.append(
                {
                    "keyword": kw,
                    "n": r["n"],
                    "articles": arts,
                    "outlets": outs,
                    "baseline_median": 0.0,
                    "baseline_mean": mean,
                    "baseline_active_days": active,
                    "abs_increase": abs_inc,
                    "ratio": None,
                    "recent_3d": recent_3d,
                }
            )

    surge_candidates.sort(key=lambda x: (-x["ratio"], -x["abs_increase"], -x["outlets"], x["keyword"]))
    emerging_candidates.sort(key=lambda x: (-x["articles"], -x["outlets"], x["keyword"]))

    return {
        "ready": True,
        "target_incomplete": False,
        "baseline_days": baseline_days,
        "surge_candidates": surge_candidates if limit is None else surge_candidates[:limit],
        "emerging_candidates": emerging_candidates if limit is None else emerging_candidates[:limit],
    }


def build_reliability_summary(series: dict, target_day: str, baseline_days: list[str]) -> dict:
    """급증·키워드 결과와 분리된 데이터 신뢰도 요약을 만든다."""
    day_meta = series["day_by_date"].get(target_day, {})
    target_incomplete = not _is_complete(day_meta) if day_meta else True
    b_start = baseline_days[0] if baseline_days else None
    b_end = baseline_days[-1] if baseline_days else None
    if b_start and b_end:
        cal_days = (dt.date.fromisoformat(b_end) - dt.date.fromisoformat(b_start)).days + 1
        incomp_in_span = sum(
            1
            for r in series["day_rows"]
            if b_start <= r["date"] <= b_end and not _is_complete(r)
        )
    else:
        cal_days = 0
        incomp_in_span = 0

    return {
        "target_incomplete": target_incomplete,
        "target_flags": _split_flags(day_meta.get("flags")),
        "target_coverage": float(day_meta["coverage"]) if day_meta.get("coverage") not in (None, "") else 0.0,
        "target_runs": int(day_meta["runs"]) if day_meta.get("runs") not in (None, "") else 0,
        "target_max_gap_h": float(day_meta["max_gap_h"]) if day_meta.get("max_gap_h") not in (None, "") else None,
        "baseline_complete_days": len(baseline_days),
        "baseline_start": b_start,
        "baseline_end": b_end,
        "baseline_calendar_days": cal_days,
        "incomplete_days_in_baseline_span": incomp_in_span,
    }


def analyze_day(
    data_dir: str | Path,
    cfg: dict | None = None,
    target_day: str | None = None,
    *,
    apply_aliases: bool = True,
    min_articles: int = DEFAULT_MIN_ARTICLES,
    new_min_articles: int = DEFAULT_NEW_MIN_ARTICLES,
    min_outlets: int = DEFAULT_MIN_OUTLETS,
    min_ratio: float | None = DEFAULT_MIN_RATIO,
    min_abs_increase: float | None = DEFAULT_MIN_ABS_INCREASE,
    limit: int = DEFAULT_LIMIT,
    iso_week_min_complete: int = DEFAULT_ISO_WEEK_MIN_COMPLETE,
    top_n: int = DEFAULT_TOP_N,
    group_emerging: bool = False,
) -> dict:
    """일별·주별 집계, 신규 키워드, 급증 후보, 데이터 신뢰도를 읽기 전용으로 통합 반환한다."""
    cfg = cfg or load_settings()
    if target_day is not None:
        _validate_day(target_day)
    series = load_complete_series(data_dir, cfg=cfg, apply_aliases=apply_aliases)
    if target_day is None:
        target_day = series["complete_days"][-1] if series["complete_days"] else series["latest_recorded_day"]

    if target_day is None:
        empty_res = {
            "target_day": None,
            "ready": False,
            "params": {
                "baseline_days_required": int(cfg["baseline_days_required"]),
                "apply_aliases": apply_aliases,
                "min_articles": min_articles,
                "new_min_articles": new_min_articles,
                "min_outlets": min_outlets,
                "min_ratio": min_ratio,
                "min_abs_increase": min_abs_increase,
                "limit": limit,
                "iso_week_min_complete": iso_week_min_complete,
            },
            "notes": analysis_notes(min_articles=min_articles, min_outlets=min_outlets),
            "reliability": build_reliability_summary(series, "", []),
            "daily_summary": None,
            "new_keywords": {"status": "no_data", "items": []},
            "surge_candidates": [],
            "emerging_candidates": [],
            "weekly_summary": [],
        }
        if group_emerging:
            empty_res["emerging_groups"] = []
        return empty_res

    surge_res = find_surge_candidates(
        series,
        target_day,
        cfg,
        min_articles=min_articles,
        min_outlets=min_outlets,
        min_ratio=min_ratio,
        min_abs_increase=min_abs_increase,
        limit=None if group_emerging else limit,
    )
    daily_summary = build_daily_summary(series, target_day, top_n=top_n)
    new_keywords = find_new_keywords(
        series,
        target_day,
        new_min_articles=new_min_articles,
        min_outlets=min_outlets,
        limit=limit,
    )
    weekly_summary = aggregate_weekly(
        series,
        iso_week_min_complete=iso_week_min_complete,
        top_n=top_n,
    )
    reliability = build_reliability_summary(series, target_day, surge_res["baseline_days"])

    res = {
        "target_day": target_day,
        "ready": surge_res["ready"],
        "params": {
            "baseline_days_required": int(cfg["baseline_days_required"]),
            "apply_aliases": apply_aliases,
            "min_articles": min_articles,
            "new_min_articles": new_min_articles,
            "min_outlets": min_outlets,
            "min_ratio": min_ratio,
            "min_abs_increase": min_abs_increase,
            "limit": limit,
            "iso_week_min_complete": iso_week_min_complete,
        },
        "notes": analysis_notes(min_articles=min_articles, min_outlets=min_outlets),
        "reliability": reliability,
        "daily_summary": daily_summary,
        "new_keywords": new_keywords,
        "surge_candidates": surge_res["surge_candidates"][:limit],
        "emerging_candidates": surge_res["emerging_candidates"][:limit],
        "weekly_summary": weekly_summary,
    }
    if group_emerging:
        res["emerging_groups"] = group_emerging_candidates(surge_res["emerging_candidates"])[:limit]
    return res
