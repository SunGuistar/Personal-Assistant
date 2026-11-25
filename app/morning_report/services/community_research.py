"""公开社区检索：从任务与资讯标题概括公开主题，按报告日与主题缓存结果。"""

from __future__ import annotations

import re
from datetime import datetime, timezone, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..adapters import community
from ..models import CommunitySearchCache

CST = timezone(timedelta(hours=8))
MAX_TOPICS = 3

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_URL = re.compile(r"https?://\S+", re.I)
_PHONE = re.compile(r"\d{7,}")
_HANDLE = re.compile(r"@[\w.-]{2,}")


def public_topic(title: str | None) -> str:
    """把任务/资讯标题概括为可对外发送的公开主题；去除私人标识与长数字。"""

    text = str(title or "")
    text = _EMAIL.sub(" ", text)
    text = _URL.sub(" ", text)
    text = _HANDLE.sub(" ", text)
    text = _PHONE.sub(" ", text)
    text = re.split(r"[。！？；;:：\n]", text, maxsplit=1)[0]
    return re.sub(r"\s+", " ", text).strip()[:40]


def build_topics(personal: dict, news_titles: list[str], limit: int = MAX_TOPICS) -> list[dict]:
    """只从今日待办和公开资讯标题生成主题；不读取重要信息、备忘或计划原文。"""

    topics: list[dict] = []
    seen: set[str] = set()

    def add(topic: str, kind: str, source_id: str | None) -> None:
        if topic and topic not in seen and len(topics) < limit:
            seen.add(topic)
            topics.append({"topic": topic, "kind": kind, "source_id": source_id})

    for record in list(personal.get("today_pending") or []) + list(personal.get("daily_pending") or []):
        add(public_topic(record.get("title")), "task", record.get("source_id"))
    for title in news_titles:
        add(public_topic(title), "news", None)
    return topics


def _save(mr: Session, report_date: str, topic: str, status: str, reason: str,
          results: list[dict]) -> None:
    row = mr.scalar(select(CommunitySearchCache).where(
        CommunitySearchCache.report_date == report_date,
        CommunitySearchCache.topic == topic))
    now = datetime.now(CST).isoformat()
    if row is None:
        mr.add(CommunitySearchCache(report_date=report_date, topic=topic, status=status,
                                    reason=reason, results=results, queried_at=now))
    else:
        row.status, row.reason, row.results = status, reason, results
        row.queried_at = now
    mr.commit()


def _overall(per_topic: list[dict]) -> tuple[str, str]:
    statuses = {row["status"] for row in per_topic}
    if statuses == {"ok"}:
        return "ok", ""
    if statuses == {"failed"}:
        return "failed", "社区检索失败，未能取得公开社区资料"
    if statuses == {"empty"}:
        return "empty", "未找到与今日主题相关的公开社区线索"
    notes = [f"「{row['topic']}」{row['reason'] or '未取得结果'}" for row in per_topic
             if row["status"] != "ok"]
    return "partial", "；".join(notes)


def prepare(mr: Session, report_date: str, personal: dict, news_titles: list[str],
            settings, cancel_token=None) -> dict:
    """检索社区资料；同日同主题的有效结果复用，空/失败下次重试。"""

    from .cancel import check_cancel

    topics = build_topics(personal, news_titles)
    if not topics:
        return {"status": "skipped", "topics": [], "per_topic": [], "results": [],
                "reused_topics": [], "queried_topics": [], "reason": ""}
    collected: list[dict] = []
    per_topic: list[dict] = []
    reused: list[str] = []
    queried: list[str] = []
    for entry in topics:
        check_cancel(cancel_token)
        topic = entry["topic"]
        cached = mr.scalar(select(CommunitySearchCache).where(
            CommunitySearchCache.report_date == report_date,
            CommunitySearchCache.topic == topic))
        if cached is not None and cached.status == "ok":
            hits = [dict(row) for row in (cached.results or [])]
            status, reason = "ok", ""
            reused.append(topic)
        else:
            try:
                found = community.search(topic, base_url=settings.community_search_url,
                                         limit=settings.community_search_limit)
                hits = [{"title": hit.title, "url": hit.url, "snippet": hit.snippet,
                         "source": hit.source, "topic": topic} for hit in found]
                status = "ok" if hits else "empty"
                reason = "" if hits else "未找到相关社区线索"
            except Exception as exc:  # 网络、解析或隔离拒绝均按检索失败处理
                hits, status, reason = [], "failed", f"检索失败（{type(exc).__name__}）"
            queried.append(topic)
            _save(mr, report_date, topic, status, reason, hits)
        numbered = []
        for hit in hits:
            numbered.append({**hit, "id": f"community:{len(collected) + len(numbered) + 1}"})
        collected.extend(numbered)
        per_topic.append({"topic": topic, "kind": entry["kind"], "status": status,
                          "reason": reason, "results": numbered})
    status, reason = _overall(per_topic)
    return {"status": status, "topics": topics, "per_topic": per_topic,
            "results": collected, "reused_topics": reused,
            "queried_topics": queried, "reason": reason}