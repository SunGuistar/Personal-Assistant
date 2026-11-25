"""采集管线：中新网官方热点排行与 AIHOT 当期日报 → 持久化。

规则（V3 T04）：
- 国内/国际按采集时官方热点榜收录，不按发布时间筛选；缺失时间保留并如实展示。
- AI 资讯以 AIHOT 最新日报为唯一来源：日报成员按"属于当期日报"收录，不受逐条原文发布时间的窗口限制
  （日报归属窗口与原文发布时间分开记录）；日期不符/访问失败/异常响应走可区分的来源失败降级，不用旧日报冒充。
- 中新网两类官方热点排行各只检查前 10 条；保留原榜单顺序与独立条目，不去重、不补其他来源。
- 跨午夜任务不重新获取外部资讯，只沿用原报告日已取得的材料；缺失时说明「已换日」。
- 单个或全部来源缺失均不阻塞个人部分：记录真实错误与覆盖缺口，run 状态 degraded。
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..adapters import NewsCandidate
from ..adapters import aihot, chinanews
from ..adapters.http_common import FetchError
from ..models import EventGroup, NewsItem, RunLog, RunRecord
from . import progress as progress_mod

logger = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))
# 事件归组：标题字符 bigram Jaccard 阈值（保守偏高，宁可漏归不可误并）
EVENT_GROUP_THRESHOLD = 0.55
# 旧策略已合并过独立条目，不能用于新报告。
COLLECTION_STRATEGY = "cnn_official_hot10_v6_independent_ai_daily"


def saved_category_counts(mr: Session, collect_run_id: int) -> dict[str, int]:
    """本次采集实际保存的分类计数，含无可靠时间的条目。"""
    counts = {"domestic": 0, "international": 0, "ai": 0}
    counts.update(dict(mr.execute(
        select(NewsItem.category, func.count(NewsItem.id))
        .where(NewsItem.run_id == collect_run_id).group_by(NewsItem.category)
    ).all()))
    return counts




def collection_needs_refresh(mr: Session, collect_run_id: int) -> bool:
    """来源失败或任一大类零条才补采；去重后不足十条不算缺失。"""
    summary = collection_summary(mr, collect_run_id)
    counts = saved_category_counts(mr, collect_run_id)
    return bool(summary.get("source_failures")) or any(
        counts.get(category, 0) == 0
        for category in ("domestic", "international", "ai"))

def category_errors(summary: dict, counts: dict | None = None) -> dict[str, str]:
    """按新闻类别保留真实来源错误；无候选也明确说明，不阻止个人部分生成。"""

    counts = counts if counts is not None else summary.get("by_category", {})
    failures = summary.get("source_failures") or {}
    gaps = summary.get("fetch_gaps") or {}
    errors = {}
    for category, source, label in (("domestic", "chinanews_domestic", "中新网国内"),
                                    ("international", "chinanews_international", "中新网国际"),
                                    ("ai", "aihot", "AIHOT")):
        if category in gaps:
            errors[category] = gaps[category]
        elif source in failures:
            prefix = "AIHOT：" if source == "aihot" else f"{label}获取失败："
            errors[category] = prefix + failures[source]
        elif counts.get(category) == 0:
            errors[category] = f"{label}本期没有可用资讯"
    return errors

def _now() -> str:
    return datetime.now(CST).isoformat()


def log_run(mr: Session, run_id: int, stage: str, message: str,
            level: str = "info", detail: dict | None = None) -> None:
    mr.add(RunLog(run_id=run_id, stage=stage, level=level, message=message[:500], detail=detail))
    mr.commit()


def content_hash(title: str, source_url: str) -> str:
    norm = (title.strip().lower() + "|" + source_url.strip().lower()).encode("utf-8")
    return hashlib.sha1(norm).digest().hex()


def _bigrams(text: str) -> set[str]:
    t = "".join(ch for ch in text if not ch.isspace())
    return {t[i:i + 2] for i in range(len(t) - 1)} or ({t} if t else set())


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


def _group_events(mr: Session, items: list[NewsItem]) -> None:
    """同 category 内按标题相似度归组（保留独立记录，仅打组标）。"""

    by_cat: dict[str, list[NewsItem]] = {}
    for it in items:
        by_cat.setdefault(it.category, []).append(it)
    for cat, group_items in by_cat.items():
        reps: list[tuple[EventGroup, set[str]]] = []
        for it in group_items:
            grams = _bigrams(it.title)
            matched_idx = None
            for idx, (eg, egrams) in enumerate(reps):
                if _jaccard(grams, egrams) >= EVENT_GROUP_THRESHOLD:
                    matched_idx = idx
                    break
            if matched_idx is None:
                eg = EventGroup(category=cat, key_terms=sorted(grams)[:10])
                mr.add(eg)
                mr.flush()
                reps.append((eg, grams))
                it.event_group_id = eg.id
            else:
                eg, egrams = reps[matched_idx]
                reps[matched_idx] = (eg, egrams | grams)
                it.event_group_id = eg.id


def _in_window(published: str | None, start: str, end: str) -> bool:
    if not published:
        return False
    try:
        stamp = datetime.fromisoformat(published)
        return stamp.tzinfo is not None and datetime.fromisoformat(start) <= stamp < datetime.fromisoformat(end)
    except (TypeError, ValueError):
        return False


def collection_summary(mr: Session, run_id: int) -> dict:
    detail = mr.execute(select(RunLog.detail).where(
        RunLog.run_id == run_id, RunLog.stage == "collect",
        RunLog.message == "采集完成").order_by(RunLog.id.desc()).limit(1)).scalar()
    return detail or {}


def collection_is_current(mr: Session, run_id: int) -> bool:
    return collection_summary(mr, run_id).get("collection_strategy") == COLLECTION_STRATEGY


def _category_counts(items: list[NewsCandidate]) -> dict:
    return {cat: sum(i.category == cat for i in items) for cat in ("domestic", "international", "ai")}


def run_collect(mr: Session, run_id: int, cancel_token=None, *, allow_network: bool = True,
                report_day_is_current=None) -> dict:
    """执行一期采集（run_record 已建好 pending）。返回覆盖摘要。

    cancel_token：源之间的协作式取消检查点（正在进行的 HTTP 请求自然完成后停止）。
    allow_network=False：跨午夜任务只登记缺口，不重新获取外部资讯。
    """

    from .cancel import GenerationCancelled, check_cancel

    run = mr.get(RunRecord, run_id)
    run.status = "running"
    run.started_at = _now()
    mr.commit()
    tracker = progress_mod.ProgressTracker(mr, run_id)
    tracker.stage_started("collect", f"窗口 {run.window_start[:16]} ~ {run.window_end[:16]}")
    log_run(mr, run_id, "collect", f"开始采集，窗口 {run.window_start} ~ {run.window_end}")

    notes: list[str] = []
    fetch_gaps: dict[str, str] = {}
    midnight_gaps = {
        "domestic": "已换日，未取得该报告日的榜单",
        "international": "已换日，未取得该报告日的榜单",
        "ai": "已换日，未取得该报告日的 AIHOT 日报",
    }
    ranking_options = {"report_day_is_current": report_day_is_current} if report_day_is_current else {}
    if allow_network:
        sources = {
            "aihot": lambda: aihot.fetch_daily(run.run_date),
            "chinanews_domestic": lambda: chinanews.fetch_hot_ranked("domestic", run.window_start, run.window_end,
                                                                   cancel_check=lambda: check_cancel(cancel_token),
                                                                   **ranking_options),
            "chinanews_international": lambda: chinanews.fetch_hot_ranked("international", run.window_start, run.window_end,
                                                                        cancel_check=lambda: check_cancel(cancel_token),
                                                                        **ranking_options),
        }
    else:
        sources = {}
        fetch_gaps.update(midnight_gaps)
        notes.append("已换日，仅沿用原报告日已取得的材料，不重新获取外部资讯")

    candidates: list[NewsCandidate] = []
    failures: dict[str, str] = {}
    per_source = {name: 0 for name in sources}
    for name, fn in sources.items():
        check_cancel(cancel_token)  # 安全检查点：用户停止则不再启动后续来源
        category = "ai" if name == "aihot" else name.removeprefix("chinanews_")
        if report_day_is_current is not None and not report_day_is_current():
            fetch_gaps[category] = midnight_gaps[category]
            continue
        try:
            got = fn()
            per_source[name] = len(got)
            if not got:
                notes.append(f"{name} 本期没有可用候选")
            for warning in dict.fromkeys(
                    w for item in got for w in (item.raw.get("daily_parse_warnings") or [])):
                if warning not in notes:
                    notes.append(warning)
            candidates.extend(got)
            log_run(mr, run_id, "collect", f"{name} 获取 {len(got)} 条", detail={"adapter": name})
        except GenerationCancelled:
            raise
        except FetchError as exc:
            if exc.reason == midnight_gaps[category]:
                fetch_gaps[category] = exc.reason
            else:
                failures[name] = exc.reason
            log_run(mr, run_id, "collect", f"{name} 获取失败：{exc.reason}", level="warning")
        except Exception as exc:  # 解析等未预期错误同样降级记录
            failures[name] = f"{type(exc).__name__}: {exc}"
            log_run(mr, run_id, "collect", f"{name} 处理异常：{failures[name]}", level="warning")
    tracker.stage_progress("collect",
                           summary=f"已获取 {len(candidates)} 条候选",
                           data={"per_source": per_source, "raw_by_category": _category_counts(candidates)})
    # 国内/国际按官方榜单收录；发布时间仅作展示，不决定是否进入正文。
    daily = [c for c in candidates if c.raw.get("daily_member")]
    windowed = [c for c in candidates if not c.raw.get("daily_member") and (
        c.category in ("domestic", "international") or
        _in_window(c.published_at, run.window_start, run.window_end))]
    clues = [c for c in candidates if not c.raw.get("daily_member")
             and c.category not in ("domestic", "international") and c.published_at is None]
    dropped = len(candidates) - len(windowed) - len(clues) - len(daily)

    # V3 不对资讯去重：国内/国际保留榜单顺序，AI 保留日报展示顺序，独立条目分别保存。
    domestic = sorted((c for c in windowed if c.category == "domestic"),
                      key=lambda c: (c.raw.get("rank") or 10**9))
    international = sorted((c for c in windowed if c.category == "international"),
                           key=lambda c: (c.raw.get("rank") or 10**9))
    ordered = domestic + international + daily + clues
    if daily:
        notes.append(f"AIHOT 当期日报成员 {len(daily)} 条按日报归属收录（日报窗口独立于原文发布时间）")
    if "aihot" in failures:
        notes.append("AIHOT 最新日报不可用，本期 AI 标题列表缺失")
    if clues:
        notes.append(f"{len(clues)} 条候选缺少可靠发布时间，仅保留为线索，不直接进入正文新闻")
    for source in failures:
        notes.append(f"{source} 获取失败，本期覆盖可能不足")
    for category, title in (("domestic", "国内"), ("international", "国际")):
        count = sum(i.category == category for i in ordered)
        if count < 10:
            notes.append(f"{title}官方榜单候选仅 {count} 条，不用其他来源或重复条目补位")

    items = [
        NewsItem(
            run_id=run_id, category=c.category, title=c.title[:500], summary=c.summary,
            source_name=c.source_name, source_url=c.source_url, published_at=c.published_at,
            content_hash=content_hash(c.title, c.source_url),
            dedupe_status="unique", raw_ref={**c.raw, "adapter": c.adapter},
        )
        for c in ordered
    ]
    # 同一来源新闻重新采集时继承用户星标，不参与模型筛选或清理。
    hashes = [item.content_hash for item in items]
    important_hashes = set(mr.execute(select(NewsItem.content_hash).where(
        NewsItem.content_hash.in_(hashes), NewsItem.is_important.is_(True))).scalars()) if hashes else set()
    for item in items:
        item.is_important = item.content_hash in important_hashes
    mr.add_all(items)
    mr.flush()
    _group_events(mr, items)
    mr.commit()

    summary = {
        "window": f"{run.window_start} ~ {run.window_end}",
        "per_source": per_source,
        "collection_strategy": COLLECTION_STRATEGY,
        "coverage_notes": notes,
        "raw_by_category": _category_counts(candidates),
        "windowed_by_category": _category_counts(windowed),
        "in_window": len(windowed),
        "clue_only": len(clues),
        "out_of_window_dropped": dropped,
        "duplicates_merged": 0,
        "saved_unique": len(items),
        "ai_daily_members": sum(1 for i in items if (i.raw_ref or {}).get("daily_member")),
        "by_category": saved_category_counts(mr, run_id),
        "event_groups": len({i.event_group_id for i in items if i.event_group_id}),
        "source_failures": failures,
        "fetch_gaps": fetch_gaps,
        "crossed_midnight": bool(fetch_gaps),
    }
    errors = category_errors(summary)
    summary["category_errors"] = errors
    log_run(mr, run_id, "collect", "采集完成", detail=summary)
    tracker.stage_completed("collect",
                            status="warning" if errors else "success", reason="；".join(errors.values()),
                            summary=f"榜单及其他有效候选 {len(windowed)} 条，保存 {len(items)} 条",
                            data={"in_window": len(windowed), "saved": len(items),
                                  "by_category": summary["by_category"],
                                  "ai_daily_members": summary["ai_daily_members"],
                                  "duplicates_merged": 0, "event_groups": summary["event_groups"],
                                  "source_failures": failures, "fetch_gaps": fetch_gaps,
                                  "category_errors": errors, "per_source": per_source,
                                  "coverage_notes": notes,
                                  "raw_by_category": summary["raw_by_category"],
                                  "windowed_by_category": summary["windowed_by_category"]})
    run.finished_at = _now()
    if errors or failures or notes:
        run.status = "degraded"
        run.error = "; ".join(list(errors.values()) + notes)[:500]
    else:
        run.status = "success"
    mr.commit()
    return summary


def create_collect_run(mr: Session, report_date: str) -> RunRecord:
    end = datetime.fromisoformat(report_date).date()
    start = end - timedelta(days=1)
    run = RunRecord(
        run_date=report_date, kind="collect", status="pending",
        window_start=datetime(start.year, start.month, start.day, 8, 0, tzinfo=CST).isoformat(),
        window_end=datetime(end.year, end.month, end.day, 8, 0, tzinfo=CST).isoformat(),
    )
    mr.add(run)
    mr.commit()
    return run
