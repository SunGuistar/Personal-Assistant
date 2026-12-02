from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.morning_report.api import report
from app.morning_report.adapters import aihot, chinanews, NewsCandidate
from app.morning_report.models import NewsItem, ReportVersion, RunLog, RunRecord
from app.morning_report.services import news_pipeline, report_service
from app.morning_report.services import hub_readonly
from tests.test_morning_stage4_graph import _deps


@pytest.fixture
def accepted_at(monkeypatch):
    instant = datetime(2026, 11, 24, 23, 59, tzinfo=timezone(timedelta(hours=8)))
    monkeypatch.setattr(report, "_beijing_now", lambda: instant, raising=False)
    return instant


def test_manual_request_freezes_date_and_window(fclient, monkeypatch, accepted_at):
    calls = []

    def submit(kind, run_id, callback):
        calls.append((kind, run_id))
        return True

    monkeypatch.setattr(fclient.app.state.mr_runner, "submit", submit)
    response = fclient.post("/api/morning/regenerate", json={})
    assert response.status_code == 202
    run_id = response.json()["run_id"]
    assert calls == [("generate", run_id)]
    with fclient.app.state.mr_session_factory() as session:
        run = session.get(RunRecord, run_id)
        assert run.run_date == "2026-11-24"
        assert run.created_at == accepted_at.isoformat()
        assert run.window_start == "2026-11-23T00:00:00+08:00"
        assert run.window_end == "2026-11-24T00:00:00+08:00"


@pytest.mark.parametrize("has_news", [True, False])
def test_news_only_request_skips_personal_data_and_agent(fclient, monkeypatch, accepted_at, has_news):
    commands = []
    runner = fclient.app.state.mr_runner

    def submit(kind, run_id, callback):
        commands.append(callback)
        return True

    def forbidden(*args, **kwargs):
        pytest.fail("news-only generation accessed personal data or an agent")

    def fetch_ranked(category, *args, **kwargs):
        if not has_news:
            return []
        return [NewsCandidate(category, f"{category} 要闻", "摘要", "中新网",
                              f"https://example.com/{category}", None, "chinanews", {"rank": 1})]

    monkeypatch.setattr(runner, "submit", submit)
    monkeypatch.setattr(report_service, "_beijing_today", lambda: accepted_at.date().isoformat())
    monkeypatch.setattr(report_service, "LangChainSubagentRunner", forbidden)
    monkeypatch.setattr(hub_readonly, "load_readonly_context_incremental", forbidden)
    monkeypatch.setattr(chinanews, "fetch_hot_ranked", fetch_ranked)
    monkeypatch.setattr(aihot, "fetch_daily", lambda day: [])

    response = fclient.post("/api/morning/regenerate", json={"skip_agent": True, "client_request_id": "news"})
    assert response.status_code == 202
    run_id = response.json()["run_id"]
    replay = fclient.post("/api/morning/regenerate", json={"client_request_id": "news"})
    assert replay.json()["run_id"] == run_id
    assert len(commands) == 1
    with fclient.app.state.mr_session_factory() as session:
        commands[0](session, run_id)

    snapshot = fclient.get(f"/api/morning/progress?run_id={run_id}").json()
    stages = {row["stage"]: row for row in snapshot["stages"]}
    for stage in ("personal_analysis", "advice", "evaluation"):
        assert stages[stage]["status"] == "skipped"
        assert stages[stage]["reason"] == "本次仅采集新闻"
    assert fclient.get(f"/api/morning/usage?run_id={run_id}").json()["totals"]["calls"] == 0

    result = fclient.get("/api/morning/report?scope=today").json()
    if has_news:
        assert result["generation_mode"] == "news_only"
        assert "domestic 要闻" in result["content_md"]
        assert "今日建议" not in result["content_md"]
        assert "advice" not in result["sections"]
        assert result["sections"]["news_content"]["categories"]["domestic"]
    else:
        assert result is None
        assert snapshot["run"]["unpublished_reason"].startswith("未发布：资讯缺口")
        assert "建议" not in snapshot["run"]["unpublished_reason"]


@pytest.mark.parametrize("date", ["", "20261124", "2026-11-23", "2026-11-25", "2026-11-31"])
def test_invalid_report_date_creates_no_task(fclient, monkeypatch, accepted_at, date):
    def submit(*args):
        pytest.fail("invalid request submitted a task")

    monkeypatch.setattr(fclient.app.state.mr_runner, "submit", submit)
    response = fclient.post("/api/morning/regenerate", json={"report_date": date})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_report_date"
    with fclient.app.state.mr_session_factory() as session:
        assert session.scalars(select(RunRecord)).all() == []


def test_generation_started_after_midnight_keeps_the_original_report_day(fclient, monkeypatch, accepted_at):
    commands = []
    runner = fclient.app.state.mr_runner

    def submit(kind, run_id, callback):
        commands.append(callback)
        return True

    monkeypatch.setattr(runner, "submit", submit)
    monkeypatch.setattr(runner, "token_for", lambda run_id: None)
    monkeypatch.setattr(aihot, "fetch_daily", lambda day: [])
    monkeypatch.setattr(chinanews, "fetch_hot_ranked",
                        lambda category, *args, **kwargs: [NewsCandidate(
                            category, f"{category} 要闻", "摘要", "中新网",
                            f"https://example.com/{category}", None, "chinanews", {"rank": 1})])
    real_generate = report_service.run_generate

    def generate_with_fake_agents(session, run_id, settings, **kwargs):
        return real_generate(session, run_id, settings, deps_override=_deps(fclient, run_id=run_id), **kwargs)

    monkeypatch.setattr(report_service, "run_generate", generate_with_fake_agents)
    response = fclient.post("/api/morning/regenerate", json={"report_date": "2026-11-24"})
    assert response.status_code == 202
    # 原报告日已有可复用资讯：跨午夜执行时沿用材料，仍能发布并保留原报告日。
    with fclient.app.state.mr_session_factory() as session:
        collect = news_pipeline.create_collect_run(session, "2026-11-24")
        collect.status = "success"
        session.add(NewsItem(run_id=collect.id, category="domestic", title="原报告日要闻",
                             summary="摘要", source_name="中新网",
                             source_url="https://example.com/d", content_hash="d",
                             dedupe_status="unique", raw_ref={"rank": 1}))
        session.add(RunLog(run_id=collect.id, stage="collect", message="采集完成",
                           detail={"collection_strategy": news_pipeline.COLLECTION_STRATEGY}))
        session.commit()
    next_day = accepted_at + timedelta(minutes=2)
    monkeypatch.setattr(report, "_beijing_now", lambda: next_day)
    monkeypatch.setattr(report_service, "_now", lambda: next_day.isoformat())
    with fclient.app.state.mr_session_factory() as session:
        commands[0](session, response.json()["run_id"])

    assert fclient.get("/api/morning/report?scope=today").json() is None
    result = fclient.get("/api/morning/report?report_date=2026-11-24").json()
    assert result["report_date"] == "2026-11-24"
    assert result["window_start"] == "2026-11-23T00:00:00+08:00"
    assert result["window_end"] == "2026-11-24T00:00:00+08:00"
    assert result["generation_mode"] == "manual"


def test_today_query_excludes_previous_day_and_unpublished_versions(fclient, accepted_at):
    factory = fclient.app.state.mr_session_factory
    with factory() as session:
        session.add(ReportVersion(report_date="2026-11-23", version_no=1, status="published",
                                  title="旧版", sections={}, content_md="旧版"))
        session.add(ReportVersion(report_date="2026-11-24", version_no=1, status="blocked",
                                  title="未发布", sections={}, content_md="未发布"))
        session.commit()

    assert fclient.get("/api/morning/report?scope=today").json() is None
    assert fclient.get("/api/morning/report").json()["title"] == "旧版"

    with factory() as session:
        session.add_all([
            ReportVersion(report_date="2026-11-24", version_no=3, status="published",
                          title="本日最新版", sections={}, content_md="最新版"),
            ReportVersion(report_date="2026-11-24", version_no=2, status="published",
                          title="本日首版", sections={}, content_md="首版"),
        ])
        session.commit()

    assert fclient.get("/api/morning/report?scope=today").json()["title"] == "本日最新版"
    assert fclient.get("/api/morning/report").json()["title"] == "本日首版"
    assert fclient.get("/api/morning/report?report_date=2026-11-24&version_no=2").json()["title"] == "本日首版"
    assert fclient.get("/api/morning/report?scope=today&version_no=2").status_code == 422


@pytest.mark.parametrize("path", ["/runs/collect", "/runs/generate", "/reassemble"])
def test_retired_endpoint_cannot_submit_tasks(fclient, monkeypatch, path):
    def submit(*args):
        pytest.fail("retired endpoint submitted a task")

    monkeypatch.setattr(fclient.app.state.mr_runner, "submit", submit)
    response = fclient.post(f"/api/morning{path}", json={"version_id": 1})
    assert response.status_code == 404
    with fclient.app.state.mr_session_factory() as session:
        assert session.scalars(select(RunRecord)).all() == []
