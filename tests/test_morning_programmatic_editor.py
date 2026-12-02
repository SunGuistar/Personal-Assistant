"""正文组装零模型调用，兼容历史目标分析记录。"""
import json
from types import SimpleNamespace
from app.morning_report.graph.workflow import node_editor, node_advice
from tests.test_morning_stage4_graph import _initial, _deps


def test_editor_never_calls_llm_and_keeps_personal_and_action_fields():
    class Forbidden:
        def chat(self, *a, **kw): raise AssertionError("unexpected model call")
    state = _initial()
    state.update(news_selection={"domestic": [{"id": 1}], "international": [{"id": 2}]},
        goal_result={"status": "failed", "error": "TypeError"},
        advice_result={"status": "ok", "advices": [{
            "content": "检查方案", "destination": "daily_plan", "destination_label": "每日计划",
            "basis": "已有待办", "next_step": "列出缺口", "priority": "今日优先",
            "evidence": [{"source_id": "daily_tasks:2", "title": "未完成任务",
                          "status": "未完成", "time": "2026-11-10"}],
            "evaluation": {"status": "passed", "reason": ""}}]})
    deps = SimpleNamespace(cancel_token=None, progress=None, llm=Forbidden(), record=lambda *a: (_ for _ in ()).throw(AssertionError("unexpected token write")))
    draft = node_editor(state, deps)["draft"]
    assert "我的昨日" not in draft
    assert "1. **检查方案**（去向：每日计划）" in draft
    assert "依据：已有待办" in draft and "下一步：列出缺口" in draft and "评估：通过" in draft
    assert "依据记录：daily_tasks:2「未完成任务」（未完成，2026-11-10）" in draft
    assert "## 四、信息说明" in draft and "### AI" in draft


def test_malformed_combined_advice_explicitly_fails(fclient):
    class Agent:
        def run(self, *args, **kwargs):
            return json.dumps({"advices": {"content": "不是数组"}})
    result = node_advice(_initial(), _deps(fclient, subagents=Agent()))["advice_result"]
    assert result["status"] == "failed" and result["error"] == "ValueError"
    assert result["advices"] == []


def test_legacy_yesterday_keeps_validated_items():
    from app.morning_report.services.report_assembly import validate_yesterday
    raw = {"version": 1, "completed": [], "goal_progress": [], "attention": [],
           "questions": [{"id": "q1", "title": "确认昨日情况", "summary": "当前证据不足。",
                          "detail": "", "kind": "unknown", "evidence_ids": []}],
           "additional": [], "notices": []}
    assert validate_yesterday(raw, {})["questions"][0]["title"] == "确认昨日情况"
