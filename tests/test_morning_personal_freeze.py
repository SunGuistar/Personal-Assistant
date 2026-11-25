# -*- coding: utf-8 -*-
"""T07 冻结本轮输入与按类别增量读取个人记录。"""

from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import select

from app.morning_report.config import MRSettings
from app.morning_report.models import NewsItem, RunLog, RunRecord
from app.morning_report.services import news_pipeline, report_service
from app.morning_report.services.hub_readonly import load_readonly_context_incremental

DATE = "2026-11-24"
WINDOW = ("2026-11-23T00:00:00+08:00", "2026-11-24T00:00:00+08:00")
CONFIRMABLE = {"daily_tasks", "long_term_plans", "important_infos", "memos", "books"}


def _hub(tmp_path) -> sqlite3.Connection:
    path = tmp_path / "hub.db"
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE daily_tasks(id integer primary key, task_date text, title text, content text,
            task_type text, done integer, completed_at text, is_important integer, sort_order integer,
            created_at text, updated_at text);
        CREATE TABLE long_term_plans(id integer primary key, title text, description text, goal text,
            status text, is_important integer, target_date text, sort_order integer, completed_at text,
            created_at text, updated_at text);
        CREATE TABLE important_infos(id integer primary key, title text, content text, sort_order integer,
            created_at text, updated_at text);
        CREATE TABLE memos(id integer primary key, title text, content text, sort_order integer,
            created_at text, updated_at text);
        CREATE TABLE books(id integer primary key, title text, status text, note text, sort_order integer,
            created_at text, updated_at text);
        CREATE TABLE book_notes(id integer primary key, book_id integer, filename text, created_at text);
    """)
    stamp = "2026-11-24T08:00:00+08:00"
    db.execute("INSERT INTO daily_tasks VALUES (1,'2026-11-24','今日待办','',?,0,NULL,0,0,?,?)",
               ("daily", stamp, stamp))
    db.execute("INSERT INTO long_term_plans VALUES (1,'长期目标','','',?,1,'2026-12-01',0,NULL,?,?)",
               ("in_progress", stamp, stamp))
    db.execute("INSERT INTO important_infos VALUES (1,'重要安排','周五面试',0,?,?)", (stamp, stamp))
    db.execute("INSERT INTO memos VALUES (1,'想法','',0,?,?)", (stamp, stamp))
    db.execute("INSERT INTO books VALUES (1,'一本书','reading','',0,?,?)", (stamp, stamp))
    db.execute("INSERT INTO book_notes VALUES (1,1,'读书笔记','2026-11-24T08:00:00+08:00')")
    db.commit()
    return db


def _load(fclient, path, report_date=DATE, run_id=1):
    with fclient.app.state.mr_session_factory() as mr:
        return load_readonly_context_incremental(
            path, WINDOW[0], WINDOW[1], cache_mr=mr, report_date=report_date, run_id=run_id)


def test_first_read_freezes_all_confirmable_categories(fclient, tmp_path):
    db = _hub(tmp_path)
    path = tmp_path / "hub.db"
    try:
        context = _load(fclient, path)
    finally:
        db.close()

    reuse = context["source_meta"]["reuse"]
    assert set(reuse["reused"]) == set()
    assert set(reuse["reread"]) == CONFIRMABLE | {"book_notes"}
    assert context["today_pending"][0]["title"] == "今日待办"


def test_unchanged_categories_are_reused_and_unconfirmable_is_reread(fclient, tmp_path):
    db = _hub(tmp_path)
    path = tmp_path / "hub.db"
    try:
        _load(fclient, path, run_id=1)
        context = _load(fclient, path, run_id=2)
    finally:
        db.close()

    reuse = context["source_meta"]["reuse"]
    assert set(reuse["reused"]) == CONFIRMABLE
    assert reuse["reread"] == ["book_notes"]


def test_only_changed_category_is_reread(fclient, tmp_path):
    db = _hub(tmp_path)
    path = tmp_path / "hub.db"
    try:
        _load(fclient, path, run_id=1)
        db.execute("UPDATE daily_tasks SET title='新的待办', updated_at='2026-11-24T09:00:00+08:00' WHERE id=1")
        db.commit()
        context = _load(fclient, path, run_id=2)
    finally:
        db.close()

    reread = set(context["source_meta"]["reuse"]["reread"])
    reread.discard("book_notes")
    assert reread == {"daily_tasks"}
    assert context["today_pending"][0]["title"] == "新的待办"
    assert context["longterm_highlight"][0]["title"] == "长期目标"


def test_new_report_day_reads_everything_again(fclient, tmp_path):
    db = _hub(tmp_path)
    path = tmp_path / "hub.db"
    try:
        _load(fclient, path, report_date=DATE, run_id=1)
        context = _load(fclient, path, report_date="2026-11-25", run_id=2)
    finally:
        db.close()

    assert set(context["source_meta"]["reuse"]["reused"]) == set()


class SnapshotCaptured(Exception):
    pass


class FakeSubagents:
    def __init__(self, settings):
        self.recorder = None

    def configure_context(self, *args):
        pass

    def tools_for(self, name):
        return []

    def run(self, *args):
        raise AssertionError("快照捕获前不调用模型")


def _seed_collect(mr) -> None:
    collect = news_pipeline.create_collect_run(mr, DATE)
    collect.status = "success"
    for category in ("domestic", "international"):
        mr.add(NewsItem(run_id=collect.id, category=category, title=f"{category} 新闻",
                        summary="摘要", source_name="中新网",
                        source_url=f"https://example.com/{category}",
                        content_hash=category, dedupe_status="unique", raw_ref={}))
    mr.add(NewsItem(run_id=collect.id, category="ai", title="AI 新闻", summary="摘要",
                    source_name="AIHOT", source_url="https://example.com/ai", content_hash="ai",
                    dedupe_status="unique",
                    raw_ref={"daily_member": True, "daily_date": DATE, "display_order": 1}))
    mr.add(RunLog(run_id=collect.id, stage="collect", message="采集完成", detail={
        "collection_strategy": news_pipeline.COLLECTION_STRATEGY, "source_failures": {}}))
    mr.commit()


def _run_generate(fclient, monkeypatch, captured: dict, settings: MRSettings) -> int:
    async def execute(deps, initial, run_id):
        captured.update(initial)
        raise SnapshotCaptured()

    monkeypatch.setattr(report_service, "_execute", execute)
    monkeypatch.setattr(report_service, "LangChainSubagentRunner", FakeSubagents)
    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        run = RunRecord(run_date=DATE, kind="generate", status="pending")
        mr.add(run)
        mr.commit()
        rid = run.id
        with pytest.raises(SnapshotCaptured):
            report_service.run_generate(mr, rid, settings, mode="manual",
                                        mr_session_factory=sf)
    return rid


def test_generation_freezes_input_and_reuses_unchanged_categories(fclient, monkeypatch, tmp_path):
    db = _hub(tmp_path)
    path = tmp_path / "hub.db"
    settings = MRSettings(schedule_enabled=False, personal_db_path=str(path))
    try:
        with fclient.app.state.mr_session_factory() as mr:
            _seed_collect(mr)

        first: dict = {}
        _run_generate(fclient, monkeypatch, first, settings)
        assert first["personal"]["today_pending"][0]["title"] == "今日待办"

        db.execute("UPDATE daily_tasks SET title='运行中修改的待办', updated_at='2026-11-24T10:00:00+08:00' WHERE id=1")
        db.commit()
        assert first["personal"]["today_pending"][0]["title"] == "今日待办"  # 本轮输入已冻结

        second: dict = {}
        second_rid = _run_generate(fclient, monkeypatch, second, settings)
        assert second["personal"]["today_pending"][0]["title"] == "运行中修改的待办"
        reread = set(second["personal"]["source_meta"]["reuse"]["reread"])
        reread.discard("book_notes")
        assert reread == {"daily_tasks"}
        assert "long_term_plans" in second["personal"]["source_meta"]["reuse"]["reused"]

        with fclient.app.state.mr_session_factory() as mr:
            detail = mr.scalar(select(RunLog.detail).where(
                RunLog.run_id == second_rid,
                RunLog.stage == "personal_context").order_by(RunLog.id.desc()))
            assert "daily_tasks" in detail["reread_categories"]
            assert "long_term_plans" in detail["reused_categories"]
    finally:
        db.close()


def test_published_evidence_is_not_rewritten_by_source_changes(fclient, tmp_path):
    from app.morning_report.models import ReportVersion

    db = _hub(tmp_path)
    try:
        with fclient.app.state.mr_session_factory() as mr:
            mr.add(ReportVersion(
                report_date="2026-11-20", version_no=1, status="published", title="冻结版",
                sections={"advice": {"status": "ok", "advices": [{
                    "content": "确认安排", "destination": "daily_plan", "destination_label": "每日计划",
                    "basis": "长期计划搁置", "next_step": "确认原待办",
                    "priority": "今日优先",
                    "evidence": [{"source_id": "daily_tasks:1", "title": "今日待办",
                                  "status": "未完成", "time": "2026-11-24"}],
                    "evaluation": {"status": "passed", "reason": ""}}]}},
                content_md="# 今日晨报：2026-11-20\n\n## 三、今日建议\n1. **确认安排**（去向：每日计划）",
                window_start="2026-11-19T00:00:00+08:00", window_end="2026-11-20T00:00:00+08:00",
                snapshot_id="snap-frozen"))
            mr.commit()

        db.execute("UPDATE daily_tasks SET title='后来改名的待办', updated_at='2026-11-24T11:00:00+08:00' WHERE id=1")
        db.commit()

        report = fclient.get("/api/morning/report", params={"report_date": "2026-11-20"}).json()
        evidence = report["sections"]["advice"]["advices"][0]["evidence"][0]
        assert evidence["title"] == "今日待办"
        assert "确认安排" in report["content_md"]
    finally:
        db.close()