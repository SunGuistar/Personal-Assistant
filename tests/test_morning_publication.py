# -*- coding: utf-8 -*-
"""T10 按实际内容决定发布或未发布。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.morning_report.api import report as report_api
from app.morning_report.config import MRSettings
from app.morning_report.graph.workflow import node_publish
from app.morning_report.models import ReportVersion, RunRecord
from app.morning_report.services import news_pipeline, report_service
from app.morning_report.services.progress import ProgressTracker
from tests.test_morning_stage4_graph import _deps, _initial

CST = timezone(timedelta(hours=8))
DATE = "2026-11-10"


def _run(fclient, status: str = "pending") -> int:
    with fclient.app.state.mr_session_factory() as mr:
        run = RunRecord(run_date=DATE, kind="generate", status=status)
        mr.add(run)
        mr.commit()
        return run.id


def _publish(fclient, state: dict, run_id: int) -> dict:
    deps = _deps(fclient, run_id=run_id)
    deps.progress = ProgressTracker(fclient.app.state.mr_session_factory, run_id)
    return node_publish(state, deps)


def _state(*, news_selection=None, advices=None, news_errors=None, empty: bool = False) -> dict:
    state = _initial()
    state["report_date"] = DATE
    state["draft"] = "# 今日晨报：2026-11-10\n\n## 三、今日建议\n1. **确认安排**（去向：每日计划）"
    state["goal_result"] = {"status": "ok", "analysis": {}}
    state["coverage_notes"] = []
    state["evaluation_result"] = {"status": "ok", "results": []}
    state["advice_result"] = {"status": "ok", "advices": advices or []}
    state["news_errors"] = news_errors or {}
    state["news_selection"] = news_selection or {"domestic": [], "international": [], "ai": []}
    if empty:
        state["news"] = []
        state["ai_daily"] = []
    return state


def _candidate() -> dict:
    return {"content": "确认安排", "destination": "daily_plan", "destination_label": "每日计划",
            "basis": "长期计划搁置", "next_step": "确认原待办", "priority": "今日优先",
            "evidence": [], "evaluation": {"status": "fact_error", "reason": "与记录冲突"}}


def test_readable_news_alone_publishes(fclient):
    state = _state(news_selection={"domestic": [{"id": 1}], "international": [], "ai": []})
    out = _publish(fclient, state, _run(fclient))

    assert out["publish"]["version_id"]
    body = fclient.get("/api/morning/report", params={"report_date": DATE}).json()
    assert body["content_md"].startswith("# 今日晨报")


def test_candidates_with_evaluation_warning_publish_and_become_latest(fclient, monkeypatch):
    monkeypatch.setattr(report_api, "_beijing_now",
                        lambda: datetime(2026, 11, 10, 12, 0, tzinfo=CST))
    with fclient.app.state.mr_session_factory() as mr:
        mr.add(ReportVersion(report_date=DATE, version_no=1, status="published", title="旧版",
                             sections={}, content_md="# 旧版",
                             window_start="x", window_end="y", snapshot_id="old"))
        mr.commit()

    state = _state(advices=[_candidate()], empty=True)
    out = _publish(fclient, state, _run(fclient))

    assert out["publish"]["version_no"] == 2
    body = fclient.get("/api/morning/report", params={"scope": "today"}).json()
    assert body["version_no"] == 2
    advice = body["sections"]["advice"]["advices"][0]
    assert advice["evaluation"]["status"] == "fact_error"
    history = fclient.get("/api/morning/history").json()["items"]
    assert history[0]["version_no"] == 2


def test_no_content_creates_no_version_and_reports_unpublished(fclient):
    state = _state(empty=True, news_errors={"ai": "AIHOT 不可用"})
    run_id = _run(fclient)
    out = _publish(fclient, state, run_id)

    assert out["publish"] == {} and out["unpublished_reason"].startswith("未发布：")
    with fclient.app.state.mr_session_factory() as mr:
        assert mr.scalars(select(ReportVersion)).all() == []
        run = mr.get(RunRecord, run_id)
        assert run.status in ("success", "degraded") and run.finished_at
    snapshot = fclient.get(f"/api/morning/progress?run_id={run_id}").json()
    assert snapshot["run"]["version_id"] is None
    assert snapshot["run"]["unpublished_reason"].startswith("未发布：资讯缺口：AIHOT 不可用")
    publish_stage = next(stage for stage in snapshot["stages"] if stage["stage"] == "publish")
    assert publish_stage["status"] == "skipped" and "未发布" in publish_stage["reason"]


def test_unpublished_run_does_not_replace_existing_version(fclient):
    with fclient.app.state.mr_session_factory() as mr:
        mr.add(ReportVersion(report_date=DATE, version_no=1, status="published", title="既有版本",
                             sections={}, content_md="# 既有版本",
                             window_start="x", window_end="y", snapshot_id="keep"))
        mr.commit()

    _publish(fclient, _state(empty=True), _run(fclient))

    body = fclient.get("/api/morning/report", params={"report_date": DATE}).json()
    assert body["version_no"] == 1 and body["content_md"] == "# 既有版本"
    history = fclient.get("/api/morning/history").json()["items"]
    assert len(history) == 1 and history[0]["version_no"] == 1


def test_generation_without_any_content_is_unpublished(fclient, monkeypatch):
    from app.morning_report.adapters import aihot, chinanews

    monkeypatch.setattr(aihot, "fetch_daily", lambda day: [])
    monkeypatch.setattr(chinanews, "fetch_hot_ranked", lambda *args, **kwargs: [])

    class Agent:
        def run(self, name, prompt, tools):
            if name == "goal_analysis":
                return json.dumps({"current_state": {"content": "证据不足", "kind": "unknown",
                                                     "evidence_ids": []},
                                   "progress": [], "risks": [], "goal_observations": [],
                                   "associations": [], "questions": [], "data_gaps": []})
            return json.dumps({"advices": []})

    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        run = RunRecord(run_date=DATE, kind="generate", status="pending")
        mr.add(run)
        mr.commit()
        rid = run.id
        out = report_service.run_generate(
            mr, rid, MRSettings(schedule_enabled=False), mode="manual",
            deps_override=_deps(fclient, subagents=Agent(), run_id=rid),
            mr_session_factory=sf,
            personal_ctx_override={"daily_done": [], "source_meta": {"status": "ok"}})

    assert out["publish"] == {} and out["unpublished_reason"].startswith("未发布：")
    snapshot = fclient.get(f"/api/morning/progress?run_id={rid}").json()
    assert snapshot["run"]["version_id"] is None
    assert "未发布" in snapshot["run"]["unpublished_reason"]
    assert fclient.get("/api/morning/report", params={"report_date": DATE}).status_code == 404