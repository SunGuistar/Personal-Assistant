"""LangGraph 晨报工作流（V0.6 §五 / V0.6.1 §3.2）。

结构：新闻整理 → 个人上下文 → GoalAnalysis → ActionSuggest → 主编
      → 发布(幂等主报告)。
LLM 与 Subagent 经 WorkflowDeps 注入：生产用真实现，测试用假实现（图结构始终真实）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Protocol, TypedDict
from urllib.parse import quote, urlsplit

from langgraph.graph import END, StateGraph

from ..services import stage_cache
from ..services.cancel import GenerationCancelled, check_cancel
from . import prompts

logger = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))


class LlmChat(Protocol):
    """与 ChatClient.chat 同签名，便于注入假实现。"""

    model: str

    def chat(self, messages: list[dict], *, json_mode: bool = True,
             tools: list[dict] | None = None, thinking: bool | None = None): ...


class SubagentRunner(Protocol):
    """目标分析与行动建议的执行器（生产实现见 subagents.py）。"""

    def run(self, name: str, prompt: str, tools: list) -> str: ...


class WorkflowDeps:
    def __init__(self, llm: LlmChat | None, subagents: SubagentRunner, mr_session_factory,
                 run_id: int, prompt_version: str = prompts.PROMPT_VERSION):
        self.llm = llm
        self.subagents = subagents
        self.mr_session_factory = mr_session_factory
        self.run_id = run_id
        self.prompt_version = prompt_version
        self.recorder = None  # callable(node, result, model, base_url)，生产注入落 TokenUsage
        self.progress = None  # ProgressTracker（可选）；节点据此上报阶段状态
        self.cancel_token = None  # CancelToken（可选）；节点入口安全检查点

    def record(self, node: str, result, client=None) -> None:
        if self.recorder is not None:
            try:
                client = client or self.llm
                self.recorder(node, result, getattr(client, "model", ""),
                              getattr(client, "base_url", ""))
            except Exception:
                logger.warning("Token 用量落库失败（不影响主流程）", exc_info=True)


class MRState(TypedDict, total=False):
    run_id: int
    snapshot_id: str
    report_date: str
    generation_mode: str
    window_start: str
    window_end: str
    news: list[dict]            # 本期采集的官方榜单新闻（不含 AI；AI 走 ai_daily 确定性组装）
    clues: list[dict]           # 无可靠时间线索
    ai_daily: list[dict]        # 当期 AIHOT 日报完整条目（去重后、按 display_order；不参与模型筛选）
    news_errors: dict[str, str]
    coverage_notes: list[str]
    evaluation_tier: str        # light/medium/heavy（受理时锁定）
    personal: dict              # hub 只读上下文
    news_selection: dict        # 资讯分析输出（缓存）
    personal_summary: str       # 个人分析输出（缓存）
    goal_result: dict
    advice_result: dict         # {status: ok/failed/no_advice, advices, reason_kind}
    evaluation_result: dict     # {status: ok/failed/skipped, tier, evaluations, results}
    draft: str                  # 主编正文 Markdown
    publish: dict               # {version_id, version_no, is_primary}
    unpublished_reason: str     # 无可发布内容时的原因
    degraded: list[str]
    status: str                 # running/success/failed/blocked
    error: str


def _json_of(content: str) -> dict:
    """严格解析 JSON 对象；不接受 Markdown 围栏或夹带的说明文字。"""
    from ..services.json_contract import parse_json_object
    return parse_json_object(content)


# ---------- AI 日报列表：确定性组装与占位符注入 ----------

AI_LIST_PLACEHOLDER = "{{AI_NEWS_LIST}}"
_MD_TITLE_ESCAPE = re.compile(r"([\\`*_\[\]])")
_AI_HEADING_RE = re.compile(r"(?m)^#{1,6}\s*AI[^\n]*$")
_ANY_HEADING_RE = re.compile(r"(?m)^#{1,6}\s")
_SECTION3_RE = re.compile(r"(?m)^#{1,6}\s*三[、.．]")
_LIST_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+[.、)])\s+")


def _md_escape_title(title: str) -> str:
    """标题中的 Markdown 特殊字符转义（破坏链接语法的括号优先）。"""

    return _MD_TITLE_ESCAPE.sub(r"\\\1", title)


def _safe_url(url) -> str:
    """只接受有效 http/https；空白与括号百分号编码，防破坏 Markdown 链接；其余丢弃。"""

    if not isinstance(url, str) or not url.strip():
        return ""
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    return quote(url, safe=":/?#[]@!$&'*+,;=%~")


def assemble_ai_list(items: list[dict]) -> str:
    """把当期 AIHOT 日报条目组装为 Markdown 列表（不去重，顺序=日报展示顺序）。"""

    lines = []
    for it in items:
        title = _md_escape_title(str(it.get("title") or "").strip()) or "（无标题）"
        url = _safe_url(it.get("url") or it.get("source_url") or "")
        lines.append(f"- [{title}]({url})" if url else f"- {title}（暂无来源链接）")
    return "\n".join(lines) if lines else "（本期 AIHOT 日报不可用或无条目，AI 资讯列表缺失）"


def _strip_model_ai_items(head: str) -> str:
    """占位符之前、最近一个 AI 小节标题之后：剔除模型自写的列表行（防虚构/改写），保留引语。"""

    lines = head.split("\n")
    ai_idx = None
    for i, line in enumerate(lines):
        if _AI_HEADING_RE.match(line.rstrip()):
            ai_idx = i
    if ai_idx is None:
        return head
    kept = [line for line in lines[ai_idx + 1:] if not _LIST_LINE_RE.match(line)]
    return "\n".join(lines[:ai_idx + 1] + kept).rstrip() + "\n"


def inject_ai_list(draft: str, block: str) -> tuple[str, bool]:
    """把组装好的 AI 列表注入正文。返回 (正文, 是否按占位符注入)。

    占位符在则替换首个、清除重复占位，并剔除占位符前模型自写的 AI 列表行；
    模型遗漏占位符时改写已有 AI 小节内容，无小节则插入到"三、"标题之前，
    仍找不到则追加到文末——不做脆弱的全文替换，不产生重复小节。
    """

    if AI_LIST_PLACEHOLDER in draft:
        first = draft.index(AI_LIST_PLACEHOLDER)
        out = _strip_model_ai_items(draft[:first]) + block + draft[first + len(AI_LIST_PLACEHOLDER):]
        return out.replace(AI_LIST_PLACEHOLDER, ""), True
    m = _AI_HEADING_RE.search(draft)
    if m:
        nxt = _ANY_HEADING_RE.search(draft, m.end())
        end = nxt.start() if nxt else len(draft)
        return draft[:m.end()] + "\n\n" + block + "\n\n" + draft[end:].lstrip("\n"), False
    m3 = _SECTION3_RE.search(draft)
    if m3:
        return draft[:m3.start()].rstrip() + "\n\n### AI\n\n" + block + "\n\n" + draft[m3.start():], False
    return draft.rstrip() + "\n\n### AI\n\n" + block, False


# ---------- 节点 ----------

def _limit_selection(selection: dict, news: list[dict]) -> dict:
    """V3 不去重：按来源顺序保留前 10 条，同标题或同链接的独立条目分别保留。"""

    output = dict(selection)
    for category in ("domestic", "international"):
        pool = {n["id"]: n for n in news if n["category"] == category}
        chosen = [item for item in selection.get(category, [])
                  if isinstance(item, dict) and item.get("id") in pool][:10]
        output[category] = chosen
    return output


def node_info_analysis(state: MRState, deps: WorkflowDeps) -> dict:
    """只按来源顺序整理新闻，不进行模型二次筛选；AIHOT 保持完整。"""
    check_cancel(deps.cancel_token)
    deps.progress and deps.progress.stage_started("info_analysis")
    selected = {}
    for category in ("domestic", "international"):
        rows = [n for n in state["news"] if n.get("category") == category]
        rows.sort(key=lambda n: (n.get("rank") or 10**9, n["id"]))
        selected[category] = [{"id": n["id"], "title": n["title"]} for n in rows]
    selected = _limit_selection(selected, state["news"])
    selected["ai"] = list(state.get("ai_daily", []))
    deps.progress and deps.progress.stage_completed("info_analysis", status="warning" if state.get("news_errors") else "success",
        reason="；".join(state.get("news_errors", {}).values()), summary="新闻按来源顺序整理，无模型筛选",
        data={"selected": {k: len(v) for k, v in selected.items()}})
    return {"news_selection": selected}


def node_personal_analysis(state: MRState, deps: WorkflowDeps) -> dict:
    check_cancel(deps.cancel_token)
    deps.progress and deps.progress.stage_started("personal_analysis")
    p = state["personal"]
    counts = {key: len(value) for key, value in p.items() if isinstance(value, list)}
    reuse = (p.get("source_meta") or {}).get("reuse") or {}
    reused, reread = reuse.get("reused") or [], reuse.get("reread") or []
    summary = (f"系统取得窗口内完成任务 {counts.get('daily_done', 0)} 条、昨日未完成 {counts.get('yesterday_pending', 0)} 条、"
               f"今日待办 {counts.get('today_pending', 0)} 条。未记录不能推断为未发生或没有进展。")
    if reused or reread:
        summary += f" 本次复用 {len(reused)} 类个人记录，重读 {len(reread)} 类。"
    deps.progress and deps.progress.stage_completed("personal_analysis", summary="个人上下文准备完成",
        data={"counts": counts, "source_id": p.get("source_meta", {}).get("source_id"),
              "source_status": p.get("source_meta", {}).get("status", "injected"),
              "reused_categories": reused, "reread_categories": reread})
    return {"personal_summary": summary}


def _decision_context(state):
    personal = dict(state.get("personal", {}))
    if "source_meta" in personal:
        personal["source_meta"] = {k: v for k, v in personal["source_meta"].items() if k != "database_path"}
    from ..services.personal_conflicts import detect
    return {"personal": personal, "goal_analysis": state.get("goal_result"),
            "conflicts": detect(personal),
            "window_start": state["window_start"], "window_end": state["window_end"]}


def _advice_context(state):
    """建议可见的冻结输入：个人记录、冲突、已采集标题与已检索社区资料。"""

    context = _decision_context(state)
    context["news_titles"] = [n.get("title") for n in (state.get("news") or [])][:20]
    context["ai_news_titles"] = [n.get("title") for n in (state.get("ai_daily") or [])][:10]
    context["community"] = state.get("community") or {}
    return context


def _evidence(state, deps, stage):
    from ..services.decision_tools import evidence_records
    records = evidence_records(state.get("personal", {}))
    for record in getattr(deps.subagents, "evidence", {}).get(stage, []):
        if record.get("source_id") in records:
            records[record["source_id"]] = record
    return records


def _agent_tools(deps, name):
    factory = getattr(deps.subagents, "tools_for", None)
    return factory(name) if factory else []


def _subagent_error_summary(exc: Exception) -> str:
    """只展示已知错误码的说明，不传播可能含私人输入的供应商报文。"""
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else {}
    code = error.get("code") if isinstance(error, dict) else None
    code = code or getattr(exc, "code", None)
    if code == "AllocationQuota.FreeTierOnly":
        return "免费额度已耗尽，供应商当前仅允许使用免费额度（AllocationQuota.FreeTierOnly）"
    return type(exc).__name__


def node_goal_analysis(state: MRState, deps: WorkflowDeps) -> dict:
    check_cancel(deps.cancel_token)
    deps.progress and deps.progress.stage_started("goal_analysis")
    try:
        content = deps.subagents.run("goal_analysis", prompts.GOAL_ANALYSIS.format(
            context=json.dumps(_decision_context(state), ensure_ascii=False)), tools=_agent_tools(deps, "goal_analysis"))
        data = _json_of(content)
        records = _evidence(state, deps, "goal_analysis")
        gaps = list(data.get("data_gaps") or [])
        for field in ("current_state", "progress", "risks", "goal_observations", "associations", "questions"):
            values = [data.get(field)] if field == "current_state" else data.get(field, [])
            if not isinstance(values, list):
                raise ValueError("invalid goal schema")
            cleaned = []
            for value in values:
                if not isinstance(value, dict):
                    continue
                refs = value.get("evidence_ids") or []
                if value.get("kind") not in ("confirmed", "analysis", "unknown") or not refs or any(ref not in records for ref in refs):
                    value = {"content": value.get("content", ""), "kind": "unknown", "evidence_ids": []}
                    gaps.append("部分判断缺少有效来源，标为尚未证实")
                cleaned.append(value)
            data[field] = (cleaned[0] if cleaned else {"content": "系统尚未取得足够证据", "kind": "unknown", "evidence_ids": []}) if field == "current_state" else cleaned
        if not any(key.startswith(("daily_tasks:", "long_term_plans:", "important_infos:", "memos:")) for key in records):
            data["current_state"] = {"content": "系统未取得相关个人记录，无法判断实际进展；不代表没有发生或没有进展", "kind": "unknown", "evidence_ids": []}
            gaps.append("个人数据缺失")
        data["data_gaps"] = list(dict.fromkeys(gaps))
        from ..services.report_assembly import validate_yesterday
        yesterday_error = None
        if "yesterday_report" in data:
            data["yesterday_report"] = validate_yesterday(data["yesterday_report"], records)
        else:
            yesterday_error = "目标分析未返回我的昨日内容"

        result = {"status": "ok", "analysis": data, "content": json.dumps(data, ensure_ascii=False)}
        if yesterday_error:
            result["yesterday_error"] = yesterday_error
    except Exception as exc:
        from ..services.cancel import GenerationCancelled
        if isinstance(exc, GenerationCancelled):
            raise
        result = {"status": "failed", "analysis": {}, "content": "系统未能取得目标分析，不能据此判断个人进展", "error": _subagent_error_summary(exc)}
    deps.progress and deps.progress.stage_completed("goal_analysis", status="success" if result["status"] == "ok" else "failed",
        summary="个人目标分析完成" if result["status"] == "ok" else "目标分析失败，已明确降级",
        reason=result.get("error", ""),
        data={"tool_calls": getattr(deps.subagents, "last_tool_calls", {}).get("goal_analysis", 0)})
    return {"goal_result": result}


ADVICE_DESTINATIONS = {"daily_plan": "每日计划", "long_term_plan": "长期计划", "memo": "随手备忘"}
ADVICE_PRIORITY_ORDER = {"今日优先": 0, "近期推进": 1, "长期关注": 2}
ADVICE_LIMIT = 3
PERSONAL_PREFIXES = ("daily_tasks:", "long_term_plans:", "important_infos:", "memos:")
EVALUATION_STATUSES = ("passed", "fact_error", "not_passed")
TIER_BASE_COUNT = {"light": 1, "medium": 5, "heavy": 10}
MAX_FACT_ERROR_EXTRA = 3
MAX_TOTAL_EVALUATIONS = 15


def _advice_evidence(records: dict, refs: list[str]) -> list[dict]:
    """生成当时的最小依据快照；发布后源记录变化不影响历史版本。"""

    snapshot = []
    for ref in refs:
        record = records.get(ref) or {}
        if record.get("done") is True:
            status = "已完成"
        elif record.get("done") is False:
            status = "未完成"
        else:
            status = str(record.get("status") or "")
        snapshot.append({
            "source_id": ref,
            "title": str(record.get("title") or record.get("content") or "").strip()[:120],
            "status": status,
            "time": record.get("completed_at") or record.get("task_date") or record.get("target_date"),
        })
    return snapshot


def _advice_reason_kind(personal: dict, *, failed: bool, rejected: int) -> str | None:
    if failed or rejected:
        return "analysis_failed"
    meta = personal.get("source_meta") or {}
    if meta.get("status") in ("failed", "empty") or meta.get("missing_tables"):
        return "data_gap"
    return "insufficient_evidence"


def _validate_advices(raw_advices, records: dict,
                      community_items: list[dict] | None = None) -> tuple[list[dict], int]:
    """校验候选建议：去向、优先级、个人依据、证据、社区引用与完成状态；最多保留三条。"""

    if not isinstance(raw_advices, list):
        return [], 1
    personal_ids = {key for key in records if key.startswith(PERSONAL_PREFIXES)}
    community_index = {item.get("id"): item for item in (community_items or [])}
    kept, rejected, seen = [], 0, set()
    for order, item in enumerate(raw_advices):
        if not isinstance(item, dict):
            rejected += 1
            continue
        refs = item.get("personal_refs") or []
        evidence_ids = item.get("evidence_ids") or []
        community_refs = item.get("community_refs") or []
        valid = (
            isinstance(item.get("content"), str) and item["content"].strip()
            and isinstance(item.get("basis"), str) and item["basis"].strip()
            and isinstance(item.get("next_step"), str) and item["next_step"].strip()
            and item.get("destination") in ADVICE_DESTINATIONS
            and item.get("priority") in ADVICE_PRIORITY_ORDER
            and isinstance(refs, list) and refs
            and all(ref in personal_ids for ref in refs)
            and isinstance(evidence_ids, list) and evidence_ids
            and all(ref in records for ref in evidence_ids)
            and isinstance(community_refs, list)
            and all(ref in community_index for ref in community_refs)
        )
        if not valid:
            rejected += 1
            continue
        key = (item["destination"], re.sub(r"\s+", "", item["next_step"]).casefold())
        if key in seen:
            rejected += 1
            continue
        if all(records[ref].get("done") or records[ref].get("status") == "completed" for ref in refs):
            rejected += 1
            continue
        seen.add(key)
        item["estimated_time"] = item.get("estimated_time") if item.get("time_basis") else None
        item["expected_value"] = item.get("expected_value") if item.get("value_basis") else None
        item["destination_label"] = ADVICE_DESTINATIONS[item["destination"]]
        item["evidence"] = _advice_evidence(records, evidence_ids)
        item["community"] = [dict(community_index[ref]) for ref in community_refs]
        item["_order"] = order
        kept.append(item)
    kept.sort(key=lambda item: (ADVICE_PRIORITY_ORDER[item["priority"]], item["_order"]))
    for item in kept:
        item.pop("_order", None)
    rejected += max(0, len(kept) - ADVICE_LIMIT)
    return kept[:ADVICE_LIMIT], rejected


def node_advice(state: MRState, deps: WorkflowDeps) -> dict:
    check_cancel(deps.cancel_token)
    deps.progress and deps.progress.stage_started("advice")
    try:
        content = deps.subagents.run("advice", prompts.ADVICE.format(
            context=json.dumps(_advice_context(state), ensure_ascii=False)), tools=_agent_tools(deps, "advice"))
        data = _json_of(content)
        records = _evidence(state, deps, "advice")
        raw_advices = data.get("advices")
        if not isinstance(raw_advices, list):
            raise ValueError("invalid advice schema")
        community = state.get("community") or {}
        kept, rejected = _validate_advices(raw_advices, records, community.get("results") or [])
        result = {"status": "ok", "advices": kept, "note": str(data.get("note") or ""),
                  "rejected_count": rejected, "reason_kind": None, "community": community}
        if not kept:
            result["reason_kind"] = _advice_reason_kind(
                state.get("personal", {}), failed=False, rejected=rejected)
        if rejected:
            result["note"] += "；部分候选缺少有效去向、个人依据或已完成，未作为行动建议发布"
    except Exception as exc:
        from ..services.cancel import GenerationCancelled
        if isinstance(exc, GenerationCancelled):
            raise
        result = {"status": "failed", "advices": [], "note": "行动建议生成失败，未编造建议",
                  "error": _subagent_error_summary(exc), "rejected_count": 0,
                  "reason_kind": "analysis_failed"}
    deps.progress and deps.progress.stage_completed("advice", status="success" if result["status"] == "ok" else "failed",
        summary=f"有效行动建议 {len(result['advices'])} 条" if result["status"] == "ok" else "建议分析失败，已明确降级",
        reason=result.get("error", ""),
        data={"advice_count": len(result["advices"]), "rejected_count": result.get("rejected_count", 0),
              "reason_kind": result.get("reason_kind"),
              "community_status": (state.get("community") or {}).get("status"),
              "community_refs": sum(len(item.get("community") or []) for item in result["advices"]),
              "tool_calls": getattr(deps.subagents, "last_tool_calls", {}).get("advice", 0)})
    return {"advice_result": result}


def _evaluation_verdicts(value: dict, count: int) -> list[dict]:
    rows = value.get("results") if isinstance(value, dict) else None
    if not isinstance(rows, list):
        raise ValueError("invalid evaluation schema")
    seen: dict[int, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid evaluation item")
        index = row.get("index")
        status = row.get("status")
        reason = row.get("reason", "")
        if (not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < count
                or status not in EVALUATION_STATUSES or not isinstance(reason, str)):
            raise ValueError("invalid evaluation item")
        seen[index] = {"status": status, "reason": reason.strip()[:300]}
    return [seen.get(i, {"status": "not_passed", "reason": "评估未返回该项结论"}) for i in range(count)]


def _evaluation_payload(state: MRState, advices: list[dict]) -> dict:
    context = _decision_context(state)
    community = state.get("community") or {}
    return {
        "personal": context["personal"],
        "conflicts": context["conflicts"],
        "news_titles": [n.get("title") for n in (state.get("news") or [])][:20]
        + [n.get("title") for n in (state.get("ai_daily") or [])][:10],
        "community": community,
        "advices": [{
            "index": index, "content": item.get("content"),
            "destination": item.get("destination"), "basis": item.get("basis"),
            "next_step": item.get("next_step"), "priority": item.get("priority"),
            "evidence": item.get("evidence"), "community": item.get("community") or [],
        } for index, item in enumerate(advices)],
    }


def _evaluate_once(deps: WorkflowDeps, state: MRState, advices: list[dict]) -> list[dict]:
    content = deps.subagents.run("evaluation", prompts.EVALUATION.format(
        context=json.dumps(_evaluation_payload(state, advices), ensure_ascii=False)), tools=[])
    return _evaluation_verdicts(_json_of(content), len(advices))


def _correction_payload(state: MRState, advices: list[dict]) -> dict:
    payload = _evaluation_payload(state, advices)
    payload["candidates"] = payload.pop("advices")
    return payload


def _correct_advices(deps: WorkflowDeps, state: MRState, records: dict,
                     advices: list[dict], fact_errors: list[tuple[int, str]]) -> list[dict] | None:
    payload = _correction_payload(state, advices)
    payload["fact_errors"] = [{"index": index, "reason": reason} for index, reason in fact_errors]
    content = deps.subagents.run("correction", prompts.CORRECTION.format(
        context=json.dumps(payload, ensure_ascii=False)), tools=[])
    community = state.get("community") or {}
    corrected, rejected = _validate_advices(_json_of(content).get("advices"), records,
                                            community.get("results") or [])
    if rejected or len(corrected) != len(advices):
        return None
    return corrected


def node_evaluate(state: MRState, deps: WorkflowDeps) -> dict:
    """按档位执行整组评估；事实错误触发修正与追加评估，逐条给出最终结论。"""

    check_cancel(deps.cancel_token)
    deps.progress and deps.progress.stage_started("evaluation")
    advice = dict(state.get("advice_result") or {})
    advices = list(advice.get("advices") or [])
    tier = state.get("evaluation_tier") or "light"
    base_count = TIER_BASE_COUNT.get(tier, TIER_BASE_COUNT["light"])
    if not advices:
        deps.progress and deps.progress.stage_completed(
            "evaluation", status="skipped", reason="本轮没有候选建议",
            summary=f"无候选建议，跳过评估（档位 {tier}）")
        return {"evaluation_result": {"status": "skipped", "tier": tier,
                                      "base_count": base_count, "results": []},
                "advice_result": {**advice, "advices": []}}

    records = _evidence(state, deps, "advice")
    current = advices
    verdicts = [{"status": "not_passed", "reason": "未取得评估结论"} for _ in current]
    base_remaining, extras, evaluations, corrections = base_count, 0, 0, 0
    rounds: list[dict] = []
    status, error = "ok", None
    try:
        while evaluations < MAX_TOTAL_EVALUATIONS:
            fact_errors = [(index, row["reason"]) for index, row in enumerate(verdicts)
                           if row["status"] == "fact_error"]
            if fact_errors and extras < MAX_FACT_ERROR_EXTRA:
                corrected = _correct_advices(deps, state, records, current, fact_errors)
                if corrected is None:
                    break  # 修正不可用：保留当前候选与事实错误结论
                current = corrected
                corrections += 1
                extras += 1
                kind = "fact_error_extra"
            elif base_remaining > 0:
                base_remaining -= 1
                kind = "base"
            else:
                break
            evaluations += 1
            verdicts = _evaluate_once(deps, state, current)
            rounds.append({"kind": kind, "results": verdicts})
    except Exception as exc:
        from ..services.cancel import GenerationCancelled
        if isinstance(exc, GenerationCancelled):
            raise
        status, error = "failed", _subagent_error_summary(exc)
        verdicts = [{"status": "not_passed", "reason": "评估失败，未取得通过结论"} for _ in current]
    for item, verdict in zip(current, verdicts):
        item["evaluation"] = verdict
    counts = {name: sum(1 for row in verdicts if row["status"] == name) for name in EVALUATION_STATUSES}
    tier_label = {"light": "轻", "medium": "中", "heavy": "重"}.get(tier, "轻")
    deps.progress and deps.progress.stage_completed(
        "evaluation", status="success" if status == "ok" else "failed",
        summary=(f"评估档位{tier_label}：{evaluations} 次，通过 {counts['passed']}，事实错误 {counts['fact_error']}，"
                 f"未取得结论 {counts['not_passed']}") if status == "ok" else "评估失败，候选标为未取得通过结论",
        reason=error or "", data={"tier": tier, "base_count": base_count,
                                  "evaluations": evaluations, "extras": extras,
                                  "corrections": corrections, "counts": counts})
    return {"evaluation_result": {"status": status, "tier": tier, "base_count": base_count,
                                  "evaluations": evaluations, "extras": extras,
                                  "corrections": corrections, "results": verdicts,
                                  "rounds": rounds, "error": error},
            "advice_result": {**advice, "advices": current}}


def _selected_with_urls(state: MRState, cat: str) -> list[dict]:
    """把资讯分析选中的条目补上 summary、source_url 与来源名称（只能使用材料内链接）。"""

    sel = state["news_selection"].get(cat) or []
    by_id = {n["id"]: n for n in state["news"]}
    out = []
    for item in sel:
        src_news = by_id.get(item.get("id")) or {}
        out.append({
            "title": item.get("title") or src_news.get("title"),
            "summary": src_news.get("summary", ""),
            "url": src_news.get("source_url", ""),
            "source_name": src_news.get("source_name", ""),
            "why": item.get("why", ""),
            "value": item.get("value", ""),
        })
    return out


def _source_news_block(state, category):
    rows = _selected_with_urls(state, category)
    pool = {n["id"]: n for n in state["news"]}
    selected = state["news_selection"].get(category, [])
    lines = []
    for item, selected_item in zip(rows, selected):
        source = pool.get(selected_item["id"], {})
        title = _md_escape_title(source.get("title") or item["title"])
        link = _safe_url(source.get("source_url", ""))
        summary = source.get("summary") or "（来源未提供可用摘要，未补写）"
        if len(summary) > 240:
            summary = summary[:240] + "…（来源摘录）"
        head = f"- **[{title}]({link})**" if link else f"- **{title}**（暂无来源链接）"
        source_name = source.get("source_name") or "中国新闻网"
        lines.append(f"{head}\n  {summary}\n  来源：{source_name}")
    error = state.get("news_errors", {}).get(category)
    if error:
        lines.insert(0, "资讯暂缺：" + error)
    return "\n\n".join(lines) or "（本期没有可用的官方热点新闻，不补造）"


def _inject_source_news(draft, category, label, block):
    placeholder = "{{" + category.upper() + "_NEWS_LIST}}"
    heading = re.search(r"(?m)^#{2,6}\s*" + label + r"\s*$", draft)
    if heading:
        nxt = _ANY_HEADING_RE.search(draft, heading.end())
        stop = nxt.start() if nxt else len(draft)
        return (draft[:heading.end()] + "\n\n" + block + "\n\n" + draft[stop:]).replace(placeholder, "")
    if placeholder in draft:
        return draft.replace(placeholder, block, 1).replace(placeholder, "")
    anchor = _AI_HEADING_RE.search(draft) or _SECTION3_RE.search(draft)
    pos = anchor.start() if anchor else len(draft)
    return draft[:pos] + f"\n\n### {label}\n\n" + block + "\n\n" + draft[pos:]



def assemble_overview(state: MRState) -> str:
    """指定顺序取来源条目，不调用模型改写标题/摘要。观点类兼容来源历史标签。"""
    chosen = []
    pool = {n["id"]: n for n in state.get("news", [])}
    for category, label in (("domestic", "国内新闻"), ("international", "国外新闻")):
        rows = state.get("news_selection", {}).get(category, [])
        if rows and rows[0].get("id") in pool:
            chosen.append((pool[rows[0]["id"]], label))
    daily = state.get("ai_daily", [])
    if daily:
        chosen.append((daily[0], "AI新闻"))
    chosen.extend((item, "技巧与观点") for item in daily
                  if item.get("section_label") in ("技巧与观点", "讨论与观点"))
    lines = []
    for item, label in chosen:
        url = _safe_url(item.get("url") or item.get("source_url") or "")
        title = _md_escape_title(str(item.get("title") or "（无标题）"))
        title = f"[{title}]({url})" if url else f"{title}（暂无来源链接）"
        summary = str(item.get("summary") or "暂无来源摘要").strip().replace("\n", " ").replace("\r", " ")
        lines.append(f"- {title}【{label}】\n  {summary}")
    return "\n\n".join(lines) or "（本期暂无可用速览资讯）"


def inject_overview(draft: str, block: str) -> str:
    heading = re.search(r"(?m)^(#{1,3})\s*(?:一[、.．]\s*)?开篇速览\s*$", draft)
    if heading:
        next_heading = re.search(r"(?m)^#{1," + str(len(heading[1])) + r"}\s+", draft[heading.end():])
        end = heading.end() + next_heading.start() if next_heading else len(draft)
        draft = draft[:heading.end()] + "\n\n" + block + "\n\n" + draft[end:]
    elif "{{OVERVIEW_LIST}}" in draft:
        draft = draft.replace("{{OVERVIEW_LIST}}", block, 1)
    else:
        anchor = re.search(r"(?m)^#{1,3}\s*二[、.．]", draft)
        pos = anchor.start() if anchor else 0
        draft = draft[:pos] + "## 一、开篇速览\n\n" + block + "\n\n" + draft[pos:]
    return draft.replace("{{OVERVIEW_LIST}}", "")

def node_editor(state: MRState, deps: WorkflowDeps) -> dict:
    check_cancel(deps.cancel_token)
    deps.progress and deps.progress.stage_started("editor")
    from ..services.report_assembly import advice_section
    advice = advice_section(state.get("advice_result", {}))
    ai_block = assemble_ai_list(state.get("ai_daily", []))
    if state.get("news_errors", {}).get("ai"):
        ai_block = "资讯暂缺：" + state["news_errors"]["ai"] + ("\n\n" + ai_block if state.get("ai_daily") else "")
    generated_at = datetime.now(CST).isoformat(timespec="seconds")
    information = "内容窗口：" + str(state.get("window_start", "")) + " ~ " + str(state.get("window_end", "")) + "。\n\n来源：中新网官方热点排行、AIHOT 当期日报与本轮个人记录。\n\n生成时间：" + generated_at
    notes = list(dict.fromkeys(state.get("coverage_notes", [])))
    if notes:
        information += "\n\n采集说明：" + "；".join(notes)
    draft = "\n\n".join([
        "# 今日晨报：" + str(state.get("report_date", "")),
        "## 一、开篇速览", assemble_overview(state),
        "## 二、重要资讯", "### 国内", _source_news_block(state, "domestic"),
        "### 国际", _source_news_block(state, "international"), "### AI", ai_block,
        "## 三、今日建议", advice, "## 四、信息说明", information,
    ])
    deps.progress and deps.progress.stage_completed(
        "editor", summary=f"程序组装正文 {len(draft)} 字，不调用模型",
        data={"ai_list_items": len(state.get("ai_daily", [])), "llm_calls": 0})
    return {"draft": draft}


def _readable_news_count(state: MRState) -> int:
    """可读资讯条数：有非空标题的已选国内/国际条目与当期 AI 日报条目。"""

    pool = {item["id"]: item for item in (state.get("news") or [])}
    count = 0
    for category in ("domestic", "international"):
        for item in (state.get("news_selection") or {}).get(category) or []:
            if not isinstance(item, dict):
                continue
            title = item.get("title") or (pool.get(item.get("id")) or {}).get("title") or ""
            if str(title).strip():
                count += 1
    count += sum(1 for item in state.get("ai_daily") or []
                 if str((item or {}).get("title") or "").strip())
    return count


def _unpublished_reason(state: MRState) -> str:
    """未发布原因：优先给出资讯缺口与建议失败，非敏感摘要。"""

    parts = []
    errors = state.get("news_errors") or {}
    if errors:
        parts.append("资讯缺口：" + "；".join(str(value) for value in errors.values()))
    advice = state.get("advice_result") or {}
    if advice.get("status") == "failed":
        parts.append("建议分析失败")
    elif not advice.get("advices"):
        parts.append("没有可发布的建议")
    return "未发布：" + ("；".join(parts) or "暂无可发布内容")


def node_publish(state: MRState, deps: WorkflowDeps) -> dict:
    check_cancel(deps.cancel_token)
    deps.progress and deps.progress.stage_started("publish")
    from sqlalchemy import func as sqla_func
    from sqlalchemy import select as sqla_select
    from sqlalchemy import update

    from ..models import ReportVersion, RunRecord, RunStage
    from ..services.progress import PUBLISHABLE_RUN_STATUS, _now, complete_publication_stage
    from ..services.report_news_content import build_news_content

    degraded = (
        state.get("coverage_notes")
        or state.get("personal", {}).get("source_meta", {}).get("status") in ("failed", "empty")
        or any(state[key].get("status") == "failed" for key in ("goal_result", "advice_result"))
        or (state.get("evaluation_result") or {}).get("status") == "failed"
    )
    status = "degraded" if degraded and state.get("generation_mode") != "reassemble" else "success"
    finished_at = _now()
    with deps.mr_session_factory() as mr:
        # 先争用同一条运行记录的写事务。停止和正式发布只能有一方先提交。
        claimed = mr.execute(update(RunRecord).where(
            RunRecord.id == state["run_id"], RunRecord.status.in_(PUBLISHABLE_RUN_STATUS),
        ).values(status=status, finished_at=finished_at, snapshot_id=state["snapshot_id"]))
        if not claimed.rowcount and (deps.progress is not None or mr.get(RunRecord, state["run_id"]) is not None):
            raise GenerationCancelled()
        advice = state.get("advice_result") or {}
        if _readable_news_count(state) == 0 and not (advice.get("advices") or []):
            reason = _unpublished_reason(state)
            stage = mr.scalar(sqla_select(RunStage).where(
                RunStage.run_id == state["run_id"], RunStage.stage == "publish"))
            if stage is not None:
                stage.status = "skipped"
                stage.summary = "未发布：暂无可发布内容"
                stage.reason = reason
                stage.finished_at = stage.last_event_at = finished_at
                stage.data = {**(stage.data or {}), "published": False, "reason": reason}
            mr.commit()
            return {"publish": {}, "status": status, "unpublished_reason": reason}
        existing = mr.execute(
            sqla_select(sqla_func.max(ReportVersion.version_no))
            .where(ReportVersion.report_date == state["report_date"])
        ).scalar() or 0
        primary_exists = mr.execute(
            sqla_select(ReportVersion.id)
            .where(ReportVersion.report_date == state["report_date"],
                   ReportVersion.is_primary.is_(True))
            .limit(1)
        ).first() is not None
        ver = ReportVersion(
            run_id=state["run_id"], report_date=state["report_date"],
            version_no=existing + 1, is_primary=not primary_exists,
            status="published", title=f"今日晨报 {state['report_date']}",
            sections={
                "news_selection": state["news_selection"],
                "news_content": build_news_content(state["news_selection"],
                    state.get("news", []) + state.get("ai_daily", []), state.get("news_errors", {})),
                **({"yesterday_content": state["yesterday_content"]}
                   if state.get("yesterday_content") is not None else {}),
                "assembly_input": {key: state.get(key, [] if key in ("news", "ai_daily", "coverage_notes") else {})
                    for key in ("news", "ai_daily", "coverage_notes", "news_errors")},
                "assembly_personal": {"daily_done": state.get("personal", {}).get("daily_done", [])},
                "personal_summary": state.get("personal_summary", ""),
                "goal": state["goal_result"],
                "advice": state["advice_result"],
                "evaluation": state.get("evaluation_result", {}),
            },
            content_md=state["draft"],
            window_start=state["window_start"], window_end=state["window_end"],
            snapshot_id=state["snapshot_id"],
            generation_mode=state.get("generation_mode", "manual"),
        )
        mr.add(ver)
        mr.flush()
        if claimed.rowcount:
            details = complete_publication_stage(mr, ver, finished_at)
            collect_stage = mr.scalar(sqla_select(RunStage).where(
                RunStage.run_id == ver.run_id, RunStage.stage == "collect"))
            if collect_stage is not None and state.get("generation_mode") != "reassemble":
                collect_stage.data = {**(collect_stage.data or {}), "selected_by_category": {
                    category: len(state["news_selection"].get(category, []))
                    for category in ("domestic", "international", "ai")}}
        else:  # 独立工作流调用没有配套的任务记录。
            details = {"version_id": ver.id, "version_no": ver.version_no, "is_primary": ver.is_primary}
        mr.commit()
        return {"publish": details, "status": status}


# ---------- 图装配 ----------

def build_workflow(deps: WorkflowDeps):
    g = StateGraph(MRState)
    g.add_node("info_analysis", _async(node_info_analysis, deps))
    g.add_node("personal_analysis", _async(node_personal_analysis, deps))
    g.add_node("goal_analysis", _async(node_goal_analysis, deps))
    g.add_node("advice", _async(node_advice, deps))
    g.add_node("evaluate", _async(node_evaluate, deps))
    g.add_node("editor", _async(node_editor, deps))
    g.add_node("publish", _async(node_publish, deps))

    g.set_entry_point("info_analysis")
    g.add_edge("info_analysis", "personal_analysis")
    g.add_edge("personal_analysis", "goal_analysis")
    g.add_edge("goal_analysis", "advice")
    g.add_edge("advice", "evaluate")
    g.add_edge("evaluate", "editor")
    g.add_edge("editor", "publish")
    g.add_edge("publish", END)
    return g


def _async(node_fn, deps):
    """同步节点 → 异步包装（独立线程执行，保证并行节点真正并发且不阻塞事件循环）。"""

    async def wrapper(state):
        return await asyncio.to_thread(node_fn, state, deps)

    return wrapper
