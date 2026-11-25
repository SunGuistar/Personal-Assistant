"""运行接口：查询新闻与日志、停止任务。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...exceptions import NotFoundError
from ..models import NewsItem, RunLog, RunRecord
from ..schemas import LogOut
from ..services.runner import stop_generation
from .deps import get_mr_session

router = APIRouter(prefix="/runs")


@router.get("/{run_id}/logs", response_model=list[LogOut])
def run_logs(run_id: int, mr: Session = Depends(get_mr_session)) -> list[LogOut]:
    if mr.get(RunRecord, run_id) is None:
        raise NotFoundError("运行记录不存在")
    rows = mr.execute(
        select(RunLog).where(RunLog.run_id == run_id).order_by(RunLog.id)
    ).scalars().all()
    return [LogOut.model_validate(r, from_attributes=True) for r in rows]


@router.get("/{run_id}/news")
def run_news(run_id: int, mr: Session = Depends(get_mr_session)) -> dict:
    run = mr.get(RunRecord, run_id)
    if run is None:
        raise NotFoundError("运行记录不存在")
    rows = mr.execute(select(NewsItem).where(NewsItem.run_id == run_id)).scalars().all()
    items = [{
        "id": r.id, "category": r.category, "title": r.title, "summary": r.summary,
        "source_name": r.source_name, "source_url": r.source_url, "published_at": r.published_at,
        "event_group_id": r.event_group_id, "is_important": bool(r.is_important),
    } for r in rows]
    return {"run_id": run_id, "status": run.status, "count": len(items), "items": items}


@router.post("/{run_id}/stop")
def stop_run(run_id: int, request: Request, mr: Session = Depends(get_mr_session)) -> dict:
    return stop_generation(mr, run_id, request.app.state.mr_runner)
