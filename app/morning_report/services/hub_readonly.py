"""hub.db（现有个人助手库）只读访问：为“我的昨日”和目标分析提供证据。

铁律：本模块只做 SELECT；不创建、不修改、不删除 hub 的任何数据。
所有函数接收调用方提供的只读意图 session（hub session_factory 产物）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...models import DailyTask, ImportantInfo, LongTermPlan


@dataclass
class PersonalContext:
    """当期个人上下文（窗口内证据 + 权威长期计划）。"""

    window_start: str
    window_end: str
    daily_done: list[dict] = field(default_factory=list)  # 窗口内完成的任务
    daily_pending: list[dict] = field(default_factory=list)
    longterm_highlight: list[dict] = field(default_factory=list)  # 标红重要计划
    longterm_active: list[dict] = field(default_factory=list)
    important_infos: list[dict] = field(default_factory=list)


def _in_window(ts: str | None, start: str, end: str) -> bool:
    if not ts:
        return False
    try:
        t = datetime.fromisoformat(ts)
    except ValueError:
        return False
    return start <= t.isoformat() < end


def load_personal_context(hub: Session, window_start: str, window_end: str) -> PersonalContext:
    """读取窗口内每日任务完成证据与长期计划（标红优先）。

    只使用带 completed_at 时间证据的记录（V0.6 §4.2：不把当前状态推断为昨日完成）。
    """

    ctx = PersonalContext(window_start=window_start, window_end=window_end)

    tasks = hub.execute(select(DailyTask)).scalars().all()
    for t in tasks:
        rec = {
            "id": t.id,
            "task_date": t.task_date,
            "title": t.title,
            "task_type": t.task_type,
            "is_important": bool(t.is_important),
            "completed_at": t.completed_at,
        }
        if t.done and _in_window(t.completed_at, window_start, window_end):
            ctx.daily_done.append(rec)
        elif not t.done and t.task_date >= window_end[:10]:
            ctx.daily_pending.append(rec)

    plans = hub.execute(select(LongTermPlan)).scalars().all()
    for p in plans:
        rec = {
            "id": p.id,
            "title": p.title,
            "description": p.description,
            "goal": p.goal,
            "status": p.status,
            "target_date": p.target_date,
        }
        if p.is_important and p.status != "completed":
            ctx.longterm_highlight.append(rec)
        elif p.status == "in_progress":
            ctx.longterm_active.append(rec)

    infos = hub.execute(select(ImportantInfo).order_by(ImportantInfo.sort_order)).scalars().all()
    ctx.important_infos = [{"id": i.id, "title": i.title, "content": i.content} for i in infos]
    return ctx


def window_for(report_date: str) -> tuple[str, str]:
    """report_date（北京时间自然日）对应的内容窗口 [前一天08:00, 当天08:00)。"""

    day = datetime.fromisoformat(report_date).date()
    start = datetime(day.year, day.month, day.day, 8, 0) - timedelta(days=1)
    end = start + timedelta(days=1)
    return start.isoformat(), end.isoformat()


# 决策工作流：独立只读连接，绝不复用可写 hub Session。
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import hashlib
from datetime import timezone

CST = timezone(timedelta(hours=8))


@contextmanager
def readonly_connection(path):
    path = Path(path).resolve(strict=True)
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    try:
        yield connection
    finally:
        connection.close()


def _stamp(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=CST) if parsed.tzinfo is None else parsed.astimezone(CST)
    except ValueError:
        return None


def decision_personal(personal: dict, window_start: str, window_end: str) -> dict:
    """模型与证据校验共用的本轮个人记录范围。"""
    start, end = _stamp(window_start), _stamp(window_end)
    task_days = {start.date().isoformat(), end.date().isoformat()}

    def in_window(value):
        stamp = _stamp(value)
        return stamp is not None and start <= stamp < end

    keys = ("longterm_highlight", "longterm_active", "longterm_on_hold",
            "important_infos", "memos")
    scoped = {key: personal[key] for key in keys if key in personal}
    scoped["daily_done"] = [r for r in personal.get("daily_done", [])
                           if in_window(r.get("completed_at"))]
    for key in ("daily_pending", "yesterday_pending", "today_pending"):
        scoped[key] = [r for r in personal.get(key, [])
                       if r.get("task_date") in task_days]
    scoped["books"] = [r for r in personal.get("books", [])
                       if r.get("status") in ("todo", "reading")
                       or in_window(r.get("recorded_at") or r.get("updated_at"))]
    scoped["book_notes"] = [r for r in personal.get("book_notes", [])
                            if in_window(r.get("recorded_at") or r.get("created_at"))]
    meta = personal.get("source_meta") or {}
    scoped["source_meta"] = {key: meta[key] for key in ("status", "missing_tables") if key in meta}
    return scoped


CONTEXT_TABLES = ("daily_tasks", "long_term_plans", "important_infos", "memos", "books", "book_notes")


def _normalize_row(table: str, row) -> dict:
    item = dict(row)
    item["source_id"] = f"{table}:{item['id']}"
    item["recorded_at"] = (item.get("completed_at") or item.get("updated_at")
                           or item.get("created_at") or item.get("uploaded_at"))
    # 附件只提供数据库已有元数据，不读取磁盘正文、不泄露附件路径。
    item.pop("path", None)
    return item


def _read_table(db, table: str) -> list[dict]:
    return [_normalize_row(table, row) for row in db.execute("SELECT * FROM " + table)]


def _table_signal(db, table: str) -> str | None:
    """只有能确认变化时才给出信号；缺 updated_at 的表一律视为无法确认。"""

    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
    if "updated_at" not in columns:
        return None
    count, stamp = db.execute(
        f"SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM {table}").fetchone()
    return f"{count}:{stamp}"


def _source_id(path: Path) -> str:
    return hashlib.sha256(str(path).casefold().encode()).hexdigest()[:16]


def _build_context(records: dict, missing: list[str], window_start: str, window_end: str,
                   start, end, source_id: str, *, reused: list[str] | None = None,
                   reread: list[str] | None = None) -> dict:
    tasks = records["daily_tasks"]
    today, yesterday = end.date().isoformat(), start.date().isoformat()
    done = [r for r in tasks if r.get("done") and _stamp(r.get("completed_at")) is not None
            and start <= _stamp(r["completed_at"]) < end]
    pending = [r for r in tasks if not r.get("done") and r.get("task_date", "") <= today]
    plans = records["long_term_plans"]
    counts = {table: len(rows) for table, rows in records.items()}
    meta = {"source_id": source_id, "readonly": True,
            "queried_at": datetime.now(CST).isoformat(), "counts": counts,
            "missing_tables": missing, "query_error": None,
            "status": "empty" if not any(counts.values()) else "ok",
            "reuse": {"reused": reused or [], "reread": reread or []}}
    return {"window_start": window_start, "window_end": window_end,
        "daily_done": done, "daily_pending": pending,
        "yesterday_pending": [r for r in pending if r.get("task_date") == yesterday],
        "today_pending": [r for r in pending if r.get("task_date") == today],
        "longterm_highlight": [r for r in plans if r.get("is_important") and r.get("status") != "completed"],
        "longterm_active": [r for r in plans if r.get("status") == "in_progress" and not r.get("is_important")],
        "longterm_on_hold": [r for r in plans if r.get("status") == "on_hold"],
        "important_infos": records["important_infos"], "memos": records["memos"],
        "books": records["books"], "book_notes": records["book_notes"],
        "history_tasks": sorted([r for r in tasks if r.get("task_date", "") <= today],
                                key=lambda r: (r.get("task_date", ""), r["id"]), reverse=True)[:200],
        "source_meta": meta}


def load_readonly_context(path, window_start, window_end):
    """读取已明确配置的数据源；不存在或异常时上抛，不猜测其他库。"""

    path = Path(path).resolve(strict=True)
    start, end = _stamp(window_start), _stamp(window_end)
    records, missing = {}, []
    with readonly_connection(path) as db:
        available = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in CONTEXT_TABLES:
            if table not in available:
                missing.append(table)
                records[table] = []
                continue
            records[table] = _read_table(db, table)
    if "daily_tasks" in missing or "long_term_plans" in missing:
        raise ValueError("configured personal database lacks required tables")
    return _build_context(records, missing, window_start, window_end, start, end, _source_id(path))


def load_readonly_context_incremental(path, window_start, window_end, *, cache_mr, report_date, run_id):
    """同报告日按类别复用冻结记录；信号变化或无法确认的类别重新读取。"""

    from ..models import PersonalContextCache

    path = Path(path).resolve(strict=True)
    start, end = _stamp(window_start), _stamp(window_end)
    records, missing, reused, reread = {}, [], [], []
    now = datetime.now(CST).isoformat()
    with readonly_connection(path) as db:
        available = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in CONTEXT_TABLES:
            if table not in available:
                missing.append(table)
                records[table] = []
                continue
            signal = _table_signal(db, table)
            cached = None
            if signal is not None:
                cached = cache_mr.scalar(select(PersonalContextCache).where(
                    PersonalContextCache.report_date == report_date,
                    PersonalContextCache.category == table))
            if cached is not None and cached.signal == signal:
                records[table] = list(cached.records or [])
                reused.append(table)
                continue
            records[table] = _read_table(db, table)
            reread.append(table)
            if signal is not None:
                if cached is None:
                    cache_mr.add(PersonalContextCache(
                        report_date=report_date, category=table, signal=signal,
                        records=records[table], run_id=run_id, frozen_at=now))
                else:
                    cached.signal = signal
                    cached.records = records[table]
                    cached.run_id = run_id
                    cached.frozen_at = now
    cache_mr.commit()
    if "daily_tasks" in missing or "long_term_plans" in missing:
        raise ValueError("configured personal database lacks required tables")
    return _build_context(records, missing, window_start, window_end, start, end, _source_id(path),
                          reused=reused, reread=reread)
