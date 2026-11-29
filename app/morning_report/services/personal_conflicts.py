"""搁置长期计划与今日待办的保守关联，仅供建议 Agent 参考。"""

from __future__ import annotations

import re

_STOP_TOKENS = {"今天", "今日", "任务", "计划", "完成", "处理", "继续", "安排", "一下", "进行"}


def _tokens(text: str) -> set[str]:
    words = set(re.findall(r"[a-z0-9_]{2,}", text.casefold()))
    clean = "".join(ch for ch in text if not ch.isspace())
    words.update(clean[i:i + 2] for i in range(len(clean) - 1))
    return {word for word in words if word not in _STOP_TOKENS}


def _related(a: str, b: str) -> bool:
    return bool(_tokens(a) & _tokens(b))


def detect(personal: dict) -> list[dict]:
    """长期计划搁置、今日仍有相关待办 → 冲突提示（最多 3 组）。"""

    tasks = personal.get("today_pending") or []
    conflicts = []
    for plan in personal.get("longterm_on_hold") or []:
        title = str(plan.get("title") or "")
        related = [task for task in tasks if _related(title, str(task.get("title") or ""))]
        if not related:
            continue
        conflicts.append({
            "plan": {"source_id": plan.get("source_id"), "title": title,
                     "status": plan.get("status")},
            "tasks": [{"source_id": task.get("source_id"), "title": task.get("title"),
                       "task_date": task.get("task_date")} for task in related[:3]],
            "summary": f"长期计划「{title}」处于搁置状态，但今日仍有相关待办；"
                       f"本次记录没有明确恢复依据，可建议先确认原待办是否继续。",
        })
        if len(conflicts) == 3:
            break
    return conflicts