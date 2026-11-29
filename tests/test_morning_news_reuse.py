# -*- coding: utf-8 -*-
"""T05 重新生成只补查缺失资讯：按类别复用、缺失来源重试与同日有效期。"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.morning_report.adapters import NewsCandidate
from app.morning_report.adapters.http_common import FetchError
from app.morning_report.config import MRSettings
from app.morning_report.models import RunRecord
from app.morning_report.services import news_pipeline, report_service
from tests.test_morning_stage4_graph import _deps

DATE = "2026-11-24"
NEXT_DATE = "2026-11-25"


def _ranking(category: str) -> list[NewsCandidate]:
    return [NewsCandidate(
        category, f"{category} {position}", f"摘要 {position}", "中国新闻网",
        f"https://example.com/{category}/{position}", None, "chinanews",
        {"selection_kind": "official_hotlist", "rank": position},
    ) for position in range(1, 11)]


def _ai_items(day: str) -> list[NewsCandidate]:
    return [NewsCandidate(
        "ai", f"AI {order}", f"AI 摘要 {order}", "AIHOT",
        f"https://example.com/ai/{order}", None, "aihot",
        {"daily_member": True, "daily_date": day, "display_order": order,
         "section_label": "模型发布/更新",
         "daily_parse_warnings": ["日报存在缺少有效标题的条目，已跳过"]},
    ) for order in (1, 2)]


def _install_sources(monkeypatch, calls: list[tuple[str, str]], *, ai_error: str | None = None) -> None:
    def fetch_daily(day: str):
        calls.append(("ai", day))
        if ai_error:
            raise FetchError("test://aihot", ai_error)
        return _ai_items(day)

    def fetch_ranking(category: str, *args, **kwargs):
        calls.append(("cn", category))
        return _ranking(category)

    monkeypatch.setattr(news_pipeline.aihot, "fetch_daily", fetch_daily)
    monkeypatch.setattr(news_pipeline.chinanews, "fetch_hot_ranked", fetch_ranking)


def _seed_collect(fclient, date: str = DATE) -> int:
    with fclient.app.state.mr_session_factory() as mr:
        run = news_pipeline.create_collect_run(mr, date)
        news_pipeline.run_collect(mr, run.id)
        return run.id


def _generate(fclient, monkeypatch, captured: dict, *, run_date: str = DATE) -> int:
    class SnapshotCaptured(Exception):
        pass

    async def execute(deps, initial, run_id):
        captured.update(initial)
        raise SnapshotCaptured()

    monkeypatch.setattr(report_service, "_execute", execute)
    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        run = RunRecord(run_date=run_date, kind="generate", status="pending")
        mr.add(run)
        mr.commit()
        rid = run.id
        with pytest.raises(SnapshotCaptured):
            report_service.run_generate(
                mr, rid, MRSettings(schedule_enabled=False), mode="manual",
                deps_override=_deps(fclient, run_id=rid), mr_session_factory=sf,
                personal_ctx_override={"daily_done": [], "source_meta": {"status": "ok"}})
    return rid


@pytest.mark.parametrize("reason", [
    "访问失败：HTTP 503",
    "返回其他日期：期望 2026-11-24，实际 2026-11-23，未按当期收录",
    "来源说明：今天没有什么热点",
    "异常响应：当期日报没有可展示条目",
])
def test_regenerate_requeries_only_the_missing_source(fclient, monkeypatch, reason):
    calls: list[tuple[str, str]] = []
    _install_sources(monkeypatch, calls, ai_error=reason)
    old_id = _seed_collect(fclient)

    with fclient.app.state.mr_session_factory() as mr:
        old_summary = news_pipeline.collection_summary(mr, old_id)
        assert old_summary["source_failures"]["aihot"] == reason
        assert news_pipeline.valid_categories(mr, old_id) == {"domestic", "international"}

    calls.clear()
    _install_sources(monkeypatch, calls)  # 本次 AIHOT 恢复；国内、国际不应再请求
    captured: dict = {}
    _generate(fclient, monkeypatch, captured)

    assert calls == [("ai", DATE)]
    assert len(captured["news"]) == 20
    assert [item["title"] for item in captured["ai_daily"]] == ["AI 1", "AI 2"]

    with fclient.app.state.mr_session_factory() as mr:
        newest = mr.scalars(select(RunRecord).where(
            RunRecord.kind == "collect").order_by(RunRecord.id.desc())).first()
        summary = news_pipeline.collection_summary(mr, newest.id)
        assert newest.id != old_id
        assert summary["reused_sources"] == ["domestic", "international"]
        assert summary["queried_sources"] == ["ai"]
        assert summary["source_failures"] == {}
        assert summary["by_category"] == {"domestic": 10, "international": 10, "ai": 2}


def test_readable_ai_daily_is_reused_without_requery(fclient, monkeypatch):
    calls: list[tuple[str, str]] = []
    _install_sources(monkeypatch, calls)
    _seed_collect(fclient)
    calls.clear()

    captured: dict = {}
    _generate(fclient, monkeypatch, captured)

    assert calls == []  # 三类都有效：沿用原采集，不再请求任何来源
    assert [item["title"] for item in captured["ai_daily"]] == ["AI 1", "AI 2"]
    with fclient.app.state.mr_session_factory() as mr:
        collects = mr.scalars(select(RunRecord).where(RunRecord.kind == "collect")).all()
        assert len(collects) == 1


def test_newer_failed_collect_does_not_hide_earlier_material(fclient, monkeypatch):
    calls: list[tuple[str, str]] = []
    _install_sources(monkeypatch, calls)
    good_id = _seed_collect(fclient)
    with fclient.app.state.mr_session_factory() as mr:
        failed = news_pipeline.create_collect_run(mr, DATE)
        failed.status = "failed"
        failed.error = "模拟采集中断"
        mr.commit()
        failed_id = failed.id

    calls.clear()
    captured: dict = {}
    _generate(fclient, monkeypatch, captured)

    assert calls == []  # 较新的失败采集不覆盖已取得的完整材料
    assert len(captured["news"]) == 20
    with fclient.app.state.mr_session_factory() as mr:
        newest = mr.scalars(select(RunRecord).where(
            RunRecord.kind == "collect").order_by(RunRecord.id.desc())).first()
        summary = news_pipeline.collection_summary(mr, newest.id)
        assert newest.id not in (good_id, failed_id)
        assert summary["reused_sources"] == ["ai", "domestic", "international"]
        assert summary["queried_sources"] == []
        assert summary["by_category"] == {"domestic": 10, "international": 10, "ai": 2}


def test_materials_from_stopped_generation_are_reusable(fclient, monkeypatch):
    calls: list[tuple[str, str]] = []
    _install_sources(monkeypatch, calls)
    _seed_collect(fclient)
    with fclient.app.state.mr_session_factory() as mr:
        mr.add(RunRecord(run_date=DATE, kind="generate", status="cancelled",
                         stop_reason="用户主动停止"))
        mr.commit()

    calls.clear()
    captured: dict = {}
    _generate(fclient, monkeypatch, captured)

    assert calls == []  # 未发布的停止任务留下的完整材料可继续复用
    assert len(captured["news"]) == 20
    with fclient.app.state.mr_session_factory() as mr:
        assert len(mr.scalars(select(RunRecord).where(RunRecord.kind == "collect")).all()) == 1


def test_next_report_day_queries_sources_again(fclient, monkeypatch):
    calls: list[tuple[str, str]] = []
    _install_sources(monkeypatch, calls)
    old_id = _seed_collect(fclient, DATE)

    calls.clear()
    captured: dict = {}
    _generate(fclient, monkeypatch, captured, run_date=NEXT_DATE)

    assert sorted(calls) == [("ai", NEXT_DATE), ("cn", "domestic"), ("cn", "international")]
    with fclient.app.state.mr_session_factory() as mr:
        newest = mr.scalars(select(RunRecord).where(
            RunRecord.kind == "collect").order_by(RunRecord.id.desc())).first()
        assert newest.id != old_id and newest.run_date == NEXT_DATE
        assert news_pipeline.collection_summary(mr, newest.id)["reused_sources"] == []


def test_progress_distinguishes_reuse_query_and_gap(fclient, monkeypatch):
    calls: list[tuple[str, str]] = []
    _install_sources(monkeypatch, calls, ai_error="访问失败：HTTP 503")
    _seed_collect(fclient)

    calls.clear()
    captured: dict = {}
    rid = _generate(fclient, monkeypatch, captured)

    assert calls == [("ai", DATE)]
    snapshot = fclient.get(f"/api/morning/progress?run_id={rid}").json()
    stage = next(row for row in snapshot["stages"] if row["stage"] == "collect")
    assert stage["status"] == "warning"
    assert "复用国内、国际" in stage["summary"] and "补查AI" in stage["summary"]
    assert stage["data"]["reused_sources"] == ["domestic", "international"]
    assert stage["data"]["queried_sources"] == ["ai"]
    assert "AIHOT" in stage["reason"] and "访问失败" in stage["reason"]