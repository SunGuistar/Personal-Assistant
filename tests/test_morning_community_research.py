# -*- coding: utf-8 -*-
"""T09 公开社区检索：主题隐私、按主题缓存、建议引用与评估核对。"""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from sqlalchemy import select

from app.morning_report.adapters import community
from app.morning_report.config import MRSettings
from app.morning_report.graph import prompts
from app.morning_report.graph.workflow import node_advice, node_evaluate
from app.morning_report.models import NewsItem, RunRecord
from app.morning_report.services import community_research, news_pipeline, report_service
from app.morning_report.services.report_assembly import advice_section
from tests.test_morning_stage4_graph import _deps, _initial

DATE = "2026-11-24"
SEARCH_URL = "https://search.example/"
SETTINGS = MRSettings(schedule_enabled=False, community_search_url=SEARCH_URL)
PERSONAL = {
    "today_pending": [{
        "source_id": "daily_tasks:1",
        "title": "准备英语口语考试 alice@example.com 13800138000 @alice",
        "content": "私人细节：给张三准备生日惊喜",
        "note": "secret-xyz",
    }],
    "memos": [{"source_id": "memos:1", "title": "私人备忘标题", "content": "不可外发"}],
    "important_infos": [{"source_id": "important_infos:1", "title": "私人重要信息", "content": "不可外发"}],
    "source_meta": {"status": "ok"},
}


def _page(*rows: tuple[str, str, str]) -> str:
    return "".join(
        f'<a rel="nofollow" class="result__a" href="{url}">{title}</a>'
        f'<a class="result__snippet" href="{url}">{snippet}</a>'
        for title, url, snippet in rows)


def _prepare(fclient, news_titles: list[str] | None = None, date: str = DATE):
    with fclient.app.state.mr_session_factory() as mr:
        return community_research.prepare(
            mr, date, PERSONAL, ["result 资讯标题"] if news_titles is None else news_titles,
            SETTINGS)


def test_public_topics_exclude_private_fields_and_identifiers(fclient):
    captured: list[str] = []

    def respond(request):
        captured.append(request.url.params.get("q", ""))
        return httpx.Response(200, text=_page(("社区结果", "https://bbs.example.com/1", "摘要")))

    with respx.mock() as mock:
        mock.get(SEARCH_URL).mock(side_effect=respond)
        result = _prepare(fclient)

    assert result["status"] == "ok"
    query = captured[0]
    assert "准备英语口语考试" in query
    for private in ("alice@example.com", "13800138000", "@alice", "张三", "secret-xyz",
                    "私人备忘标题", "私人重要信息", "memos:1", "daily_tasks:1"):
        assert private not in query
    topics = [entry["topic"] for entry in result["topics"]]
    assert "准备英语口语考试" in topics and "result 资讯标题" in topics


def test_search_result_parsing_keeps_links_and_unwraps_redirect():
    page = (_page(("直接结果", "https://example.com/a", "摘要 A"))
            + '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fbbs.example.com%2F2">'
              '跳转结果</a><a class="result__snippet" href="#">摘要 B</a>')
    hits = community.parse_results(page)
    assert [(hit.title, hit.url) for hit in hits] == [
        ("直接结果", "https://example.com/a"), ("跳转结果", "https://bbs.example.com/2")]


def test_same_day_topic_results_are_reused_and_empty_retries(fclient):
    calls = {"count": 0}

    def respond(request):
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(200, text=_page())  # 空结果
        return httpx.Response(200, text=_page(("社区结果", "https://bbs.example.com/1", "摘要")))

    with respx.mock() as mock:
        mock.get(SEARCH_URL).mock(side_effect=respond)
        first = _prepare(fclient, [])
        second = _prepare(fclient, [])
        third = _prepare(fclient, [])

    assert first["status"] == "empty" and second["status"] == "ok"
    assert calls["count"] == 2  # 空结果下次重试；ok 结果复用
    assert third["status"] == "ok" and calls["count"] == 2
    assert third["reused_topics"] and not third["queried_topics"]


def test_new_report_day_queries_again(fclient):
    calls = {"count": 0}

    def respond(request):
        calls["count"] += 1
        return httpx.Response(200, text=_page(("社区结果", f"https://bbs.example.com/{calls['count']}", "摘要")))

    with respx.mock() as mock:
        mock.get(SEARCH_URL).mock(side_effect=respond)
        _prepare(fclient, [])
        before = calls["count"]
        with fclient.app.state.mr_session_factory() as mr:
            result = community_research.prepare(mr, "2026-11-25", PERSONAL, [], SETTINGS)

    assert calls["count"] > before and result["queried_topics"]


def test_search_failure_is_reported_and_advice_still_possible(fclient, monkeypatch):
    monkeypatch.setattr(community, "search",
                        lambda *a, **kwargs: (_ for _ in ()).throw(RuntimeError("blocked")))
    result = _prepare(fclient, [])
    assert result["status"] == "failed" and "检索失败" in result["reason"]

    state = _initial()
    state["personal"] = PERSONAL
    state["community"] = result
    state["advice_result"] = {"status": "ok", "advices": []}

    class Agent:
        def run(self, name, prompt, tools):
            return json.dumps({"advices": [{
                "content": "准备英语口语考试", "destination": "daily_plan",
                "basis": "今日待办", "priority": "今日优先",
                "personal_refs": ["daily_tasks:1"], "evidence_ids": ["daily_tasks:1"],
                "community_refs": [], "next_step": "复习十分钟"}]})

    out = node_advice(state, _deps(fclient, subagents=Agent()))["advice_result"]
    assert len(out["advices"]) == 1
    assert "社区检索：" in advice_section(out) and "检索失败" in advice_section(out)


def _community_state() -> dict:
    state = _initial()
    state["personal"] = PERSONAL
    state["community"] = {
        "status": "ok",
        "reason": "",
        "results": [{"id": "community:1", "title": "社区讨论：口语练习方法",
                     "url": "https://bbs.example.com/1", "snippet": "每天十分钟跟读",
                     "source": "bbs.example.com", "topic": "准备英语口语考试"}],
    }
    return state


def test_advice_cites_community_with_verifiable_link(fclient):
    state = _community_state()

    class Agent:
        def run(self, name, prompt, tools):
            assert "https://bbs.example.com/1" in prompt and "community:1" in prompt
            return json.dumps({"advices": [{
                "content": "按社区方法练习口语", "destination": "daily_plan",
                "basis": "社区讨论与今日口语备考待办相关", "priority": "今日优先",
                "personal_refs": ["daily_tasks:1"], "evidence_ids": ["daily_tasks:1"],
                "community_refs": ["community:1"], "next_step": "跟读十分钟"}]})

    out = node_advice(state, _deps(fclient, subagents=Agent()))["advice_result"]
    item = out["advices"][0]
    assert item["community"][0]["url"] == "https://bbs.example.com/1"
    text = advice_section(out)
    assert "[社区讨论：口语练习方法](https://bbs.example.com/1)" in text
    assert "依据：社区讨论与今日口语备考待办相关" in text


def test_invalid_community_reference_rejects_candidate(fclient):
    state = _community_state()

    class Agent:
        def run(self, name, prompt, tools):
            return json.dumps({"advices": [{
                "content": "引用不存在的资料", "destination": "daily_plan",
                "basis": "社区", "priority": "今日优先",
                "personal_refs": ["daily_tasks:1"], "evidence_ids": ["daily_tasks:1"],
                "community_refs": ["community:9"], "next_step": "查看"}]})

    result = node_advice(state, _deps(fclient, subagents=Agent()))["advice_result"]
    assert result["advices"] == [] and result["reason_kind"] == "analysis_failed"


def test_evaluation_receives_community_links_and_instructions(fclient):
    state = _community_state()
    state["advice_result"] = {"status": "ok", "advices": [{
        "content": "按社区方法练习口语", "destination": "daily_plan",
        "basis": "社区讨论与今日待办相关", "priority": "今日优先",
        "personal_refs": ["daily_tasks:1"], "evidence_ids": ["daily_tasks:1"],
        "evidence": [{"source_id": "daily_tasks:1", "title": "准备口语考试",
                      "status": "未完成", "time": "2026-11-24"}],
        "community": state["community"]["results"],
    }]}
    prompts_seen: list[str] = []

    class Agent:
        def run(self, name, prompt, tools):
            prompts_seen.append(prompt)
            return json.dumps({"results": [{"index": 0, "status": "passed", "reason": ""}]})

    node_evaluate(state, _deps(fclient, subagents=Agent()))
    assert "https://bbs.example.com/1" in prompts_seen[0]
    assert "社区" in prompts.EVALUATION_SYSTEM and "不独立验证" in prompts.EVALUATION_SYSTEM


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
    mr.commit()


class SnapshotCaptured(Exception):
    pass


def test_generation_searches_once_and_reuses_on_next_run(fclient, monkeypatch):
    calls = {"count": 0}

    def respond(request):
        calls["count"] += 1
        return httpx.Response(200, text=_page(("社区结果", "https://bbs.example.com/1", "摘要")))

    captured: list[dict] = []

    async def execute(deps, initial, run_id):
        captured.append(initial)
        raise SnapshotCaptured()

    monkeypatch.setattr(report_service, "_execute", execute)
    sf = fclient.app.state.mr_session_factory
    with respx.mock() as mock:
        mock.get(SEARCH_URL).mock(side_effect=respond)
        with sf() as mr:
            _seed_collect(mr)
        for _ in range(2):
            with sf() as mr:
                run = RunRecord(run_date=DATE, kind="generate", status="pending")
                mr.add(run)
                mr.commit()
                with pytest.raises(SnapshotCaptured):
                    report_service.run_generate(
                        mr, run.id, SETTINGS, mode="manual", mr_session_factory=sf,
                        deps_override=_deps(fclient, run_id=run.id),
                        personal_ctx_override=PERSONAL)

    assert captured[0]["community"]["status"] == "ok"
    assert captured[0]["community"]["results"][0]["url"] == "https://bbs.example.com/1"
    first_calls = calls["count"]
    assert captured[1]["community"]["reused_topics"]
    assert calls["count"] == first_calls  # 同日同主题复用，不重复请求