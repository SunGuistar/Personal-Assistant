# -*- coding: utf-8 -*-
"""T06 今日建议：去向、依据快照、冲突提示、零条原因与轻档评估。"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.morning_report.config import MRSettings
from app.morning_report.graph.workflow import _decision_context, node_advice, node_evaluate
from app.morning_report.models import NewsItem, ReportVersion, RunRecord
from app.morning_report.services import news_pipeline, report_service
from app.morning_report.services.llm_router import JsonModeUnsupportedError
from app.morning_report.services.personal_conflicts import detect
from app.morning_report.services.report_assembly import advice_section
from tests.test_morning_stage4_graph import _deps, _initial

DATE = "2026-11-10"

PERSONAL = {
    "daily_done": [],
    "daily_pending": [{"id": 9, "source_id": "daily_tasks:9", "title": "背英语单词",
                       "done": False, "task_date": "2026-11-24"}],
    "today_pending": [{"id": 9, "source_id": "daily_tasks:9", "title": "背英语单词",
                       "done": False, "task_date": "2026-11-24"}],
    "longterm_on_hold": [{"id": 7, "source_id": "long_term_plans:7", "title": "英语口语计划",
                          "status": "on_hold"}],
    "important_infos": [{"id": 3, "source_id": "important_infos:3", "title": "重要安排",
                         "content": "周五面试"}],
    "memos": [{"id": 4, "source_id": "memos:4", "title": "想法"}],
    "source_meta": {"status": "ok"},
}


def _state(advices: list[dict] | None = None, personal: dict | None = None) -> dict:
    state = _initial()
    state["personal"] = personal or PERSONAL
    state["advice_result"] = {"status": "ok", "advices": advices or []}
    return state


class Agent:
    def __init__(self, payloads: dict | None = None):
        self.payloads = payloads or {}
        self.prompts: dict[str, str] = {}

    def run(self, name, prompt, tools):
        self.prompts[name] = prompt
        payload = self.payloads.get(name, {"advices": [], "note": ""})
        if isinstance(payload, Exception):
            raise payload
        return json.dumps(payload, ensure_ascii=False)


def _advice(content: str, destination: str, priority: str, refs: list[str], next_step: str,
            basis: str = "本轮记录") -> dict:
    return {"content": content, "destination": destination, "priority": priority,
            "basis": basis, "personal_refs": refs, "evidence_ids": refs, "next_step": next_step}


def test_advice_destinations_priority_and_limit(fclient):
    rows = [
        _advice("整理面试材料", "daily_plan", "今日优先", ["important_infos:3"], "列出三份材料"),
        _advice("确认英语计划是否继续", "daily_plan", "近期推进",
                ["long_term_plans:7", "daily_tasks:9"], "确认原待办是否继续"),
        _advice("记录想法", "memo", "长期关注", ["memos:4"], "写入随手备忘"),
        _advice("第四项", "long_term_plan", "长期关注", ["daily_tasks:9"], "第四步"),
    ]
    result = node_advice(_state(), _deps(fclient, subagents=Agent({"advice": {"advices": rows}})))["advice_result"]

    assert [item["content"] for item in result["advices"]] == ["整理面试材料", "确认英语计划是否继续", "记录想法"]
    assert [item["destination"] for item in result["advices"]] == ["daily_plan", "daily_plan", "memo"]
    assert all(item["destination_label"] for item in result["advices"])
    assert result["rejected_count"] == 1
    evidence = {row["source_id"]: row for row in result["advices"][1]["evidence"]}
    assert evidence["long_term_plans:7"]["status"] == "on_hold"
    assert evidence["daily_tasks:9"]["status"] == "未完成"


def test_important_info_cannot_be_a_destination(fclient):
    rows = [_advice("把重要信息加入重要信息", "important_info", "今日优先",
                    ["important_infos:3"], "复制到重要信息")]
    result = node_advice(_state(), _deps(fclient, subagents=Agent({"advice": {"advices": rows}})))["advice_result"]
    assert result["advices"] == [] and result["reason_kind"] == "analysis_failed"
    assert "暂未生成建议" in advice_section(result)


def test_stalled_plan_conflict_is_available_and_rendered(fclient):
    state = _state(personal=PERSONAL)
    conflicts = _decision_context(state)["conflicts"]
    assert conflicts and conflicts[0]["plan"]["source_id"] == "long_term_plans:7"
    assert conflicts[0]["tasks"][0]["source_id"] == "daily_tasks:9"

    agent = Agent({"advice": {"advices": [_advice(
        "确认英语计划是否继续", "daily_plan", "今日优先",
        ["long_term_plans:7", "daily_tasks:9"], "确认原待办是否继续",
        basis=conflicts[0]["summary"])]}})
    result = node_advice(state, _deps(fclient, subagents=agent))["advice_result"]

    assert "英语口语计划" in agent.prompts["advice"] and "背英语单词" in agent.prompts["advice"]
    assert {row["source_id"] for row in result["advices"][0]["evidence"]} == {
        "long_term_plans:7", "daily_tasks:9"}
    text = advice_section(result)
    assert "长期计划「英语口语计划」处于搁置状态" in text
    assert "去向：每日计划" in text and "依据记录：long_term_plans:7" in text


def test_conflict_detection_is_conservative():
    personal = {
        "longterm_on_hold": [{"source_id": "long_term_plans:1", "title": "英语口语计划", "status": "on_hold"}],
        "today_pending": [
            {"source_id": "daily_tasks:1", "title": "背英语单词", "task_date": "2026-11-24"},
            {"source_id": "daily_tasks:2", "title": "购买牛奶", "task_date": "2026-11-24"},
        ],
    }
    conflicts = detect(personal)
    assert len(conflicts) == 1
    assert [task["source_id"] for task in conflicts[0]["tasks"]] == ["daily_tasks:1"]


@pytest.mark.parametrize("payload,personal,expected", [
    ({"advices": []}, {"source_meta": {"status": "ok"}}, "insufficient_evidence"),
    ({"advices": []}, {"source_meta": {"status": "failed"}}, "data_gap"),
    ({"advices": [{"content": "缺少去向"}]}, {"source_meta": {"status": "ok"}}, "analysis_failed"),
])
def test_zero_advice_reason_is_distinguishable(fclient, payload, personal, expected):
    result = node_advice(_state(personal=personal),
                         _deps(fclient, subagents=Agent({"advice": payload})))["advice_result"]
    assert result["advices"] == [] and result["reason_kind"] == expected
    assert "暂未生成建议" in advice_section(result)


def test_advice_subagent_failure_is_analysis_failed(fclient):
    agent = Agent({"advice": RuntimeError("模型不可用")})
    result = node_advice(_state(), _deps(fclient, subagents=agent))["advice_result"]
    assert result["status"] == "failed" and result["reason_kind"] == "analysis_failed"


def _candidate(content: str) -> dict:
    return {"content": content, "destination": "daily_plan", "destination_label": "每日计划",
            "basis": "本轮记录", "next_step": "第一步", "priority": "今日优先",
            "evidence": [{"source_id": "daily_tasks:9", "title": "背英语单词", "status": "未完成"}]}


def test_evaluation_attaches_per_item_conclusions(fclient):
    state = _state([_candidate("整理面试材料"), _candidate("确认英语计划")])
    agent = Agent({"evaluation": {"results": [
        {"index": 0, "status": "passed", "reason": ""},
        {"index": 1, "status": "fact_error", "reason": "长期计划实际处于进行中"},
    ], "group_note": "整组按同一标准检查"}})

    out = node_evaluate(state, _deps(fclient, subagents=agent))

    assert out["evaluation_result"]["status"] == "ok"
    assert out["advice_result"]["advices"][0]["evaluation"]["status"] == "passed"
    assert out["advice_result"]["advices"][1]["evaluation"]["status"] == "fact_error"
    text = advice_section(out["advice_result"])
    assert "评估：通过" in text and "评估发现事实错误 — 长期计划实际处于进行中" in text


@pytest.mark.parametrize("payload", [{"results": "bad"}, JsonModeUnsupportedError("模型不支持 JSON mode")])
def test_evaluation_failure_marks_unpassed_and_keeps_candidates(fclient, payload):
    state = _state([_candidate("整理面试材料")])
    out = node_evaluate(state, _deps(fclient, subagents=Agent({"evaluation": payload})))

    assert out["evaluation_result"]["status"] == "failed"
    assert out["advice_result"]["advices"][0]["evaluation"]["status"] == "not_passed"
    assert "未取得通过结论" in advice_section(out["advice_result"])


def test_no_candidates_skips_evaluation(fclient):
    class Boom:
        def run(self, *args):
            pytest.fail("无候选时不应调用评估")

    out = node_evaluate(_state(), _deps(fclient, subagents=Boom()))
    assert out["evaluation_result"]["status"] == "skipped"


def _seed_collect(mr) -> None:
    collect = news_pipeline.create_collect_run(mr, DATE)
    collect.status = "success"
    for category in ("domestic", "international"):
        mr.add(NewsItem(run_id=collect.id, category=category, title=f"{category} 新闻",
                        summary="摘要", source_name="中新网", source_url=f"https://example.com/{category}",
                        content_hash=category, dedupe_status="unique", raw_ref={}))
    mr.add(NewsItem(run_id=collect.id, category="ai", title="AI 新闻", summary="摘要",
                    source_name="AIHOT", source_url="https://example.com/ai", content_hash="ai",
                    dedupe_status="unique",
                    raw_ref={"daily_member": True, "daily_date": DATE, "display_order": 1}))
    mr.commit()


def test_new_report_shows_only_today_advice_with_snapshots(fclient):
    class EndToEndAgent:
        def run(self, name, prompt, tools):
            if name == "goal_analysis":
                return json.dumps({"current_state": {"content": "有未完成事项", "kind": "confirmed",
                                                     "evidence_ids": ["daily_tasks:9"]},
                                   "progress": [], "risks": [], "goal_observations": [],
                                   "associations": [], "questions": [], "data_gaps": []})
            if name == "advice":
                return json.dumps({"advices": [_advice(
                    "确认英语计划是否继续", "daily_plan", "今日优先",
                    ["long_term_plans:7", "daily_tasks:9"], "确认原待办是否继续")]})
            return json.dumps({"results": [{"index": 0, "status": "passed", "reason": ""}]})

    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        _seed_collect(mr)
        run = RunRecord(run_date=DATE, kind="generate", status="pending")
        mr.add(run)
        mr.commit()
        rid = run.id
        out = report_service.run_generate(
            mr, rid, MRSettings(schedule_enabled=False), mode="manual",
            deps_override=_deps(fclient, subagents=EndToEndAgent(), run_id=rid),
            mr_session_factory=sf, personal_ctx_override=PERSONAL)

    assert out["status"] == "success"
    body = fclient.get("/api/morning/report", params={"report_date": DATE}).json()
    assert "## 三、今日建议" in body["content_md"] and "我的昨日" not in body["content_md"]
    assert "去向：每日计划" in body["content_md"] and "评估：通过" in body["content_md"]
    advice = body["sections"]["advice"]["advices"][0]
    assert [row["source_id"] for row in advice["evidence"]] == ["long_term_plans:7", "daily_tasks:9"]
    assert body["sections"]["evaluation"]["results"][0]["status"] == "passed"
    assert "yesterday_content" not in body["sections"]


def test_old_report_with_yesterday_section_stays_readable(fclient):
    old_yesterday = {"version": 1, "completed": [{
        "id": "c1", "title": "旧记录", "summary": "旧摘要", "detail": "",
        "kind": "confirmed", "evidence_ids": ["daily_tasks:1"]}],
        "goal_progress": [], "attention": [], "questions": [], "additional": [], "notices": []}
    with fclient.app.state.mr_session_factory() as mr:
        mr.add(ReportVersion(
            report_date="2026-11-01", version_no=1, status="published", title="旧晨报",
            sections={"yesterday_content": old_yesterday, "goal": {"status": "ok", "analysis": {}},
                      "advice": {"status": "ok", "advices": [{"content": "旧建议", "basis": "旧依据",
                                                              "next_step": "旧下一步"}]}},
            content_md="# 今日晨报：2026-11-01\n\n## 三、我的昨日\n旧内容\n\n## 四、今日建议\n旧建议",
            window_start="2026-10-31T00:00:00+08:00", window_end="2026-11-01T00:00:00+08:00",
            snapshot_id="snap-old"))
        mr.commit()

    body = fclient.get("/api/morning/report", params={"report_date": "2026-11-01"}).json()
    assert body["sections"]["yesterday_content"]["completed"][0]["title"] == "旧记录"
    assert "我的昨日" in body["content_md"]


def test_personal_context_endpoint_is_retired(fclient):
    response = fclient.get("/api/morning/personal_context", params={"report_date": DATE})
    assert response.status_code == 404