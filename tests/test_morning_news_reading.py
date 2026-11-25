# -*- coding: utf-8 -*-
"""T04 资讯阅读：官方榜单与当期日报、独立收录、来源缺口及跨午夜复用。

使用隔离临时库、假来源与假模型，不访问真实网络或模型。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.morning_report.adapters import aihot, chinanews, NewsCandidate
from app.morning_report.adapters.http_common import FetchError
from app.morning_report.config import MRSettings
from app.morning_report.graph.workflow import node_editor, node_publish
from app.morning_report.models import NewsItem, RunLog, RunRecord
from app.morning_report.services import news_pipeline, report_service
from tests.test_morning_stage4_graph import _deps, _initial

DATE = "2026-11-24"
PREV_DATE = "2026-11-23"


def test_official_ranking_parser_preserves_positions_without_replacement():
    links = [
        f'<a href="/gn/2026/11-24/{1 if rank == 2 else rank}.shtml">资讯 {rank}</a>'
        if rank != 4 else '<a href="/invalid">无效资讯</a>'
        for rank in range(1, 12)
    ]
    html = '<div class="hotlist">' + ''.join(links) + '</div>'

    rows = chinanews.parse_hot_ranking(html, "domestic")

    assert [row.raw["rank"] for row in rows] == [1, 2, 3, 5, 6, 7, 8, 9, 10]
    assert rows[0].source_url == rows[1].source_url


def _ranking(category: str) -> list[NewsCandidate]:
    """官方榜单前 10 条：含重复标题/链接、旧日期与无时间条目，顺序即榜单位置。"""

    rows = []
    for position in range(1, 11):
        title = "同一事件" if position in (3, 4) else f"{category}榜单 {position}"
        url = "https://example.com/dup" if position in (3, 4) else f"https://example.com/{category}/{position}"
        stamp = {1: "2026-11-20T10:00:00+08:00", 2: "2026-11-25T09:00:00+08:00"}.get(position)
        rows.append(NewsCandidate(
            category, title, f"摘要 {position}", "中国新闻网", url, stamp, "chinanews",
            {"selection_kind": "official_hotlist", "rank": position}))
    return rows


def test_official_ranking_keeps_ten_independent_entries_in_order(fclient, monkeypatch):
    monkeypatch.setattr(news_pipeline.aihot, "fetch_daily", lambda date: [])
    monkeypatch.setattr(news_pipeline.chinanews, "fetch_hot_ranked",
                        lambda category, *a, **k: _ranking(category))
    with fclient.app.state.mr_session_factory() as mr:
        run = news_pipeline.create_collect_run(mr, DATE)
        summary = news_pipeline.run_collect(mr, run.id)
        domestic = mr.execute(select(NewsItem).where(
            NewsItem.run_id == run.id, NewsItem.category == "domestic").order_by(NewsItem.id)).scalars().all()
        international = mr.execute(select(NewsItem).where(
            NewsItem.run_id == run.id, NewsItem.category == "international").order_by(NewsItem.id)).scalars().all()

    assert summary["duplicates_merged"] == 0
    assert [row.source_url for row in domestic] == [
        f"https://example.com/domestic/{position}" if position not in (3, 4) else "https://example.com/dup"
        for position in range(1, 11)]
    assert all(row.title == "同一事件" for row in domestic[2:4])  # 同标题同链接分别展示
    assert [row.published_at for row in domestic[:3]] == [
        "2026-11-20T10:00:00+08:00", "2026-11-25T09:00:00+08:00", None]  # 旧日期与无时间不筛除
    assert len(international) == 10


def test_aihot_keeps_readable_flashes_when_sections_and_fields_are_malformed():
    payload = {"report": {"date": DATE, "sections": False, "lead": {"title": 23},
                          "flashes": [{"title": 23}, {"title": "可读快讯", "links": 23}]}}

    items = aihot.parse_daily_report(payload, DATE)

    assert [item.title for item in items] == ["可读快讯"]
    assert items[0].source_url == ""
    assert items[0].raw["daily_parse_warnings"]


def test_aihot_keeps_partial_content_and_distinguishes_gaps():
    partial = {"report": {
        "date": DATE, "sections": [
            {"label": "模型发布/更新", "items": [
                {"title": "可读条目", "links": {"original": "https://example.com/a"}},
                {"title": "同链接条目", "links": {"original": "https://example.com/a"}},
            ]},
            {"label": "格式异常栏目", "items": "not-a-list"},
            "not-a-section",
        ],
        "flashes": "not-a-list",
    }}
    items = aihot.parse_daily_report(partial, DATE)
    assert [item.title for item in items] == ["可读条目", "同链接条目"]
    assert items[0].raw["daily_parse_warnings"]

    cases = [
        ({"report": {"date": DATE, "sections": []}}, "异常响应：当期日报没有可展示条目"),
        ({"report": {"date": PREV_DATE, "sections": []}}, "返回其他日期"),
        ({"report": {"date": DATE, "sections": [], "emptyReason": "今天没有什么热点"}},
         "来源说明：今天没有什么热点"),
        ({"report": {"date": DATE}}, "异常响应：日报结构异常"),
    ]
    messages = []
    for payload, expected in cases:
        with pytest.raises(FetchError) as excinfo:
            aihot.parse_daily_report(payload, DATE)
        assert expected in excinfo.value.reason
        messages.append(excinfo.value.reason)
    assert len(set(messages)) == len(messages)  # 四类缺口互相可区分


def test_display_omits_published_time_and_marks_missing_links():
    state = {
        "run_id": 1, "report_date": DATE,
        "window_start": "2026-11-23T00:00:00+08:00", "window_end": "2026-11-24T00:00:00+08:00",
        "news": [
            {"id": 1, "category": "domestic", "title": "国内无链接", "summary": "国内摘要",
             "source_name": "中国新闻网", "source_url": "", "published_at": "2026-11-23T10:00:00+08:00"},
            {"id": 2, "category": "international", "title": "国际有链接", "summary": "国际摘要",
             "source_name": "中国新闻网", "source_url": "https://example.com/intl",
             "published_at": None},
        ],
        "news_selection": {"domestic": [{"id": 1}], "international": [{"id": 2}], "ai": []},
        "ai_daily": [
            {"id": 3, "title": "AI 无链接", "url": "", "summary": "AI 摘要",
             "section_label": "模型发布/更新"},
            {"id": 3, "title": "AI 无链接", "url": "", "summary": "AI 摘要",
             "section_label": "模型发布/更新"},
        ],
        "personal": {"daily_done": []}, "news_errors": {}, "coverage_notes": [],
        "goal_result": {}, "advice_result": {},
    }
    from types import SimpleNamespace

    deps = SimpleNamespace(cancel_token=None, progress=None, llm=None, record=lambda *a: None)
    draft = node_editor(state, deps)["draft"]
    ai_block = draft.split("### AI", 1)[1].split("## 三、", 1)[0]

    assert "发布时间" not in draft
    assert "2026-11-23T10:00" not in draft
    assert "归属日" not in draft
    assert "来源：中国新闻网" in draft
    assert ai_block.count("AI 无链接（暂无来源链接）") == 2  # 独立条目分别展示
    assert "国内无链接（暂无来源链接）" in draft


def test_report_api_returns_independent_entries_through_public_surface(fclient):
    state = _initial()
    state["news"] = [
        {"id": 1, "category": "domestic", "title": "同一新闻", "summary": "摘要一",
         "source_name": "中国新闻网", "source_url": "https://example.com/same",
         "published_at": "2026-11-09T10:00:00+08:00", "content_hash": "h1"},
        {"id": 2, "category": "domestic", "title": "同一新闻", "summary": "摘要二",
         "source_name": "中国新闻网", "source_url": "https://example.com/same",
         "published_at": "2026-11-09T11:00:00+08:00", "content_hash": "h2"},
    ]
    state.update(
        news_selection={"domestic": [{"id": 1}, {"id": 2}], "international": [], "ai": []},
        ai_daily=[], goal_result={}, advice_result={}, news_errors={}, coverage_notes=[])
    from types import SimpleNamespace

    draft = node_editor(state, SimpleNamespace(
        cancel_token=None, progress=None, llm=None, record=lambda *a: None))["draft"]
    published = node_publish({**state, "draft": draft}, _deps(fclient))

    body = fclient.get("/api/morning/report", params={"report_date": "2026-11-10"}).json()
    assert published["publish"]["version_id"] == body["id"]
    domestic = body["sections"]["news_content"]["categories"]["domestic"]
    assert [item["id"] for item in domestic] == [1, 2]
    assert [item["title"] for item in domestic] == ["同一新闻", "同一新闻"]
    assert "发布时间" not in body["content_md"]


def test_crossed_midnight_reuses_original_material_without_fetch(fclient, monkeypatch):
    monkeypatch.setattr(report_service, "_beijing_today", lambda: "2026-11-25")
    monkeypatch.setattr(news_pipeline.chinanews, "fetch_hot_ranked",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应重新获取榜单")))
    monkeypatch.setattr(news_pipeline.aihot, "fetch_daily",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应重新获取日报")))

    captured = {}

    class SnapshotCaptured(Exception):
        pass

    async def execute(deps, initial, run_id):
        captured.update(initial)
        raise SnapshotCaptured()

    monkeypatch.setattr(report_service, "_execute", execute)
    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        collect = news_pipeline.create_collect_run(mr, "2026-11-24")
        collect.status = "success"
        mr.add(RunLog(run_id=collect.id, stage="collect", message="采集完成",
                      detail={"collection_strategy": news_pipeline.COLLECTION_STRATEGY}))
        for position in range(1, 11):
            mr.add(NewsItem(
                run_id=collect.id, category="domestic", title=f"原报告日国内 {position}",
                source_url=f"https://example.com/d{position}", content_hash=f"d{position}",
                raw_ref={"selection_kind": "official_hotlist", "rank": position}))
        newer = news_pipeline.create_collect_run(mr, DATE)
        newer.status = "cancelled"
        run = RunRecord(run_date="2026-11-24", kind="generate", status="pending",
                        created_at="2026-11-24T23:59:00+08:00")
        mr.add(run)
        mr.commit()
        rid = run.id

    with pytest.raises(SnapshotCaptured):
        with sf() as mr:
            report_service.run_generate(
                mr, rid, MRSettings(schedule_enabled=False), mode="manual",
                deps_override=_deps(fclient, run_id=rid), mr_session_factory=sf,
                personal_ctx_override={"daily_done": [], "source_meta": {"status": "ok"}})

    assert [item["title"] for item in captured["news"]] == [
        f"原报告日国内 {position}" for position in range(1, 11)]
    assert "已换日" not in "；".join(captured["news_errors"].values())


def test_crossed_midnight_without_material_reports_gap(fclient, monkeypatch):
    monkeypatch.setattr(report_service, "_beijing_today", lambda: "2026-11-25")
    monkeypatch.setattr(news_pipeline.chinanews, "fetch_hot_ranked",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应重新获取榜单")))
    monkeypatch.setattr(news_pipeline.aihot, "fetch_daily",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应重新获取日报")))

    captured = {}

    class SnapshotCaptured(Exception):
        pass

    async def execute(deps, initial, run_id):
        captured.update(initial)
        raise SnapshotCaptured()

    monkeypatch.setattr(report_service, "_execute", execute)
    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        run = RunRecord(run_date="2026-11-24", kind="generate", status="pending",
                        created_at="2026-11-24T23:59:00+08:00")
        mr.add(run)
        mr.commit()
        rid = run.id

    with pytest.raises(SnapshotCaptured):
        with sf() as mr:
            report_service.run_generate(
                mr, rid, MRSettings(schedule_enabled=False), mode="manual",
                deps_override=_deps(fclient, run_id=rid), mr_session_factory=sf,
                personal_ctx_override={"daily_done": [], "source_meta": {"status": "ok"}})

    assert captured["news"] == [] and captured["ai_daily"] == []
    assert captured["news_errors"]["domestic"] == "已换日，未取得该报告日的榜单"
    assert captured["news_errors"]["international"] == "已换日，未取得该报告日的榜单"
    assert captured["news_errors"]["ai"] == "已换日，未取得该报告日的 AIHOT 日报"


def test_collection_does_not_fetch_next_day_rankings_after_aihot(fclient, monkeypatch):
    today = DATE
    ranking_calls = []

    def fetch_daily(report_date):
        nonlocal today
        today = "2026-11-25"
        return []

    def fetch_ranking(category, *args, **kwargs):
        ranking_calls.append(category)
        return _ranking(category)

    monkeypatch.setattr(report_service, "_beijing_today", lambda: today)
    monkeypatch.setattr(news_pipeline.aihot, "fetch_daily", fetch_daily)
    monkeypatch.setattr(news_pipeline.chinanews, "fetch_hot_ranked", fetch_ranking)

    with fclient.app.state.mr_session_factory() as mr:
        collect = report_service._start_collection(mr, DATE, None,
                                                   report_day_is_current=lambda: today == DATE)
        gaps = news_pipeline.collection_summary(mr, collect.id)["fetch_gaps"]

    assert ranking_calls == []
    assert gaps == {"domestic": "已换日，未取得该报告日的榜单",
                    "international": "已换日，未取得该报告日的榜单"}


def test_old_deduplicated_collection_is_not_eligible_for_reuse(fclient):
    with fclient.app.state.mr_session_factory() as mr:
        collect = news_pipeline.create_collect_run(mr, DATE)
        mr.add(RunLog(run_id=collect.id, stage="collect", message="采集完成", detail={
            "collection_strategy": "cnn_official_hot10_v5_no_time_ai_daily"}))
        mr.commit()

        assert not news_pipeline.collection_is_current(mr, collect.id)


def test_ranking_response_that_arrives_after_midnight_is_not_used(monkeypatch):
    current = True

    def fetch_text(url):
        nonlocal current
        current = False
        return '<div class="hotlist"><a href="/gn/2026/11-25/1.shtml">次日资讯</a></div>'

    monkeypatch.setattr(chinanews, "fetch_text", fetch_text)

    with pytest.raises(FetchError, match="已换日"):
        chinanews.fetch_hot_ranked("domestic", "", "", report_day_is_current=lambda: current)
