# -*- coding: utf-8 -*-
"""T08 评估档位、事实错误修正与逐条最终结论。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.morning_report.api import report
from app.morning_report.graph.workflow import node_evaluate
from app.morning_report.models import RunRecord
from app.morning_report.services.report_assembly import advice_section
from tests.test_morning_stage4_graph import _deps, _initial

CST = timezone(timedelta(hours=8))
PERSONAL = {
    "daily_pending": [{"id": 9, "source_id": "daily_tasks:9", "title": "背英语单词",
                       "done": False, "task_date": "2026-11-10"}],
    "source_meta": {"status": "ok"},
}


def _candidate(content: str = "整理面试材料", next_step: str = "列出材料") -> dict:
    return {"content": content, "destination": "daily_plan", "basis": "本轮记录",
            "priority": "今日优先", "personal_refs": ["daily_tasks:9"],
            "evidence_ids": ["daily_tasks:9"], "next_step": next_step}


def _state(tier: str = "light", advices: list[dict] | None = None) -> dict:
    state = _initial()
    state["personal"] = PERSONAL
    state["evaluation_tier"] = tier
    state["advice_result"] = {"status": "ok", "advices": advices or [_candidate()]}
    return state


def _verdicts(status: str, reason: str = "") -> str:
    return json.dumps({"results": [{"index": 0, "status": status, "reason": reason}]})


def test_tier_is_locked_at_acceptance_and_replay(fclient, monkeypatch):
    accepted = datetime(2026, 11, 24, 10, 0, tzinfo=CST)
    monkeypatch.setattr(report, "_beijing_now", lambda: accepted)
    submitted = []
    monkeypatch.setattr(fclient.app.state.mr_runner, "submit",
                        lambda kind, run_id, fn: submitted.append(run_id) or True)

    first = fclient.post("/api/morning/regenerate",
                         json={"evaluation_tier": "medium", "client_request_id": "tier-1"})
    assert first.status_code == 202 and first.json()["evaluation_tier"] == "medium"
    run_id = first.json()["run_id"]
    assert submitted == [run_id]
    with fclient.app.state.mr_session_factory() as mr:
        assert mr.get(RunRecord, run_id).evaluation_tier == "medium"
    snapshot = fclient.get(f"/api/morning/progress?run_id={run_id}").json()
    assert snapshot["run"]["evaluation_tier"] == "medium"

    replay = fclient.post("/api/morning/regenerate",
                          json={"evaluation_tier": "heavy", "client_request_id": "tier-1"})
    assert replay.json()["run_id"] == run_id and replay.json()["evaluation_tier"] == "medium"
    assert submitted == [run_id]


def test_default_tier_is_light(fclient, monkeypatch):
    monkeypatch.setattr(report, "_beijing_now", lambda: datetime(2026, 11, 24, 10, 0, tzinfo=CST))
    monkeypatch.setattr(fclient.app.state.mr_runner, "submit", lambda *args: True)
    response = fclient.post("/api/morning/regenerate", json={})
    assert response.json()["evaluation_tier"] == "light"


@pytest.mark.parametrize("tier", ["extreme", "", None])
def test_unsupported_tier_creates_no_task(fclient, monkeypatch, tier):
    monkeypatch.setattr(report, "_beijing_now", lambda: datetime(2026, 11, 24, 10, 0, tzinfo=CST))
    monkeypatch.setattr(fclient.app.state.mr_runner, "submit",
                        lambda *args: pytest.fail("非法档位不应提交任务"))
    response = fclient.post("/api/morning/regenerate", json={"evaluation_tier": tier})
    assert response.status_code == 422
    with fclient.app.state.mr_session_factory() as mr:
        assert mr.scalars(select(RunRecord)).all() == []


@pytest.mark.parametrize("tier,count", [("light", 1), ("medium", 5), ("heavy", 10)])
def test_tier_runs_base_evaluations(fclient, tier, count):
    calls = {"evaluation": 0}

    class Agent:
        def run(self, name, prompt, tools):
            assert name == "evaluation"
            calls["evaluation"] += 1
            return _verdicts("passed")

    result = node_evaluate(_state(tier), _deps(fclient, subagents=Agent()))["evaluation_result"]

    assert result["tier"] == tier and result["base_count"] == count
    assert result["evaluations"] == calls["evaluation"] == count
    assert result["results"][0]["status"] == "passed"


def test_fact_error_corrects_and_re_evaluates(fclient):
    events: list[str] = []
    evaluations = 0
    corrected = _candidate("整理面试材料并核对时间", "确认面试时间")

    class Agent:
        def run(self, name, prompt, tools):
            nonlocal evaluations
            events.append(name)
            if name == "evaluation":
                evaluations += 1
                return _verdicts("fact_error", "材料时间与记录冲突") if evaluations == 1 else _verdicts("passed")
            assert name == "correction" and "材料时间与记录冲突" in prompt
            return json.dumps({"advices": [corrected]})

    out = node_evaluate(_state(), _deps(fclient, subagents=Agent()))
    result = out["evaluation_result"]

    assert events == ["evaluation", "correction", "evaluation"]
    assert result["evaluations"] == 2 and result["corrections"] == 1 and result["extras"] == 1
    advice = out["advice_result"]["advices"][0]
    assert advice["content"] == "整理面试材料并核对时间"
    assert advice["evaluation"]["status"] == "passed"
    text = advice_section(out["advice_result"])
    assert "评估：通过" in text and "评估发现事实错误" not in text


def test_unresolved_fact_error_uses_three_extras_at_most(fclient):
    calls = {"evaluation": 0, "correction": 0}

    class Agent:
        def run(self, name, prompt, tools):
            calls[name] += 1
            if name == "evaluation":
                return _verdicts("fact_error", "仍与记录冲突")
            return json.dumps({"advices": [_candidate()]})

    out = node_evaluate(_state(), _deps(fclient, subagents=Agent()))
    result = out["evaluation_result"]

    assert result["evaluations"] == 4 and result["extras"] == 3 and result["corrections"] == 3
    assert calls == {"evaluation": 4, "correction": 3}
    assert out["advice_result"]["advices"][0]["evaluation"]["status"] == "fact_error"
    assert "评估发现事实错误 — 仍与记录冲突" in advice_section(out["advice_result"])


def test_heavy_tier_caps_total_evaluations(fclient):
    calls = {"evaluation": 0}

    class Agent:
        def run(self, name, prompt, tools):
            if name == "evaluation":
                calls["evaluation"] += 1
                return _verdicts("fact_error", "持续冲突")
            return json.dumps({"advices": [_candidate()]})

    result = node_evaluate(_state("heavy"), _deps(fclient, subagents=Agent()))["evaluation_result"]

    assert result["base_count"] == 10 and result["extras"] == 3
    assert result["evaluations"] == calls["evaluation"] == 13
    assert result["evaluations"] <= 15


def test_invalid_correction_keeps_candidates_and_fact_error(fclient):
    calls = {"evaluation": 0}

    class Agent:
        def run(self, name, prompt, tools):
            if name == "evaluation":
                calls["evaluation"] += 1
                return _verdicts("fact_error", "与记录冲突")
            return json.dumps({"advices": []})  # 非法修正：条数不一致

    out = node_evaluate(_state(), _deps(fclient, subagents=Agent()))
    result = out["evaluation_result"]

    assert result["evaluations"] == 1 and result["corrections"] == 0
    assert out["advice_result"]["advices"][0]["content"] == "整理面试材料"
    assert out["advice_result"]["advices"][0]["evaluation"]["status"] == "fact_error"


def test_corrected_candidate_without_re_evaluation_is_unpassed(fclient):
    evaluations = 0

    class Agent:
        def run(self, name, prompt, tools):
            nonlocal evaluations
            if name == "correction":
                return json.dumps({"advices": [_candidate("修正后的行动", "确认时间")]})
            evaluations += 1
            if evaluations == 1:
                return _verdicts("fact_error", "时间不符")
            raise RuntimeError("复评模型不可用")

    out = node_evaluate(_state(), _deps(fclient, subagents=Agent()))
    result = out["evaluation_result"]

    assert result["status"] == "failed" and result["evaluations"] == 2
    advice = out["advice_result"]["advices"][0]
    assert advice["content"] == "修正后的行动"
    assert advice["evaluation"]["status"] == "not_passed"
    assert "未取得通过结论" in advice_section(out["advice_result"])


def test_medium_tier_keeps_checking_after_correction(fclient):
    evaluations = 0

    class Agent:
        def run(self, name, prompt, tools):
            nonlocal evaluations
            if name == "correction":
                return json.dumps({"advices": [_candidate("修正后的行动")]})
            evaluations += 1
            return _verdicts("fact_error", "冲突") if evaluations == 1 else _verdicts("passed")

    result = node_evaluate(_state("medium"), _deps(fclient, subagents=Agent()))["evaluation_result"]

    assert result["base_count"] == 5 and result["extras"] == 1
    assert result["evaluations"] == 6 and result["results"][0]["status"] == "passed"
