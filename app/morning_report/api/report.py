"""报告查询、重新生成与用量统计。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...exceptions import DomainError, NotFoundError
from ..models import ReportVersion, RunRecord, TokenUsage
from ..services.progress import published_version_id
from .deps import get_mr_session

router = APIRouter()


def _beijing_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8)))


def _version_out(v: ReportVersion, mr: Session) -> dict:
    from ..services.report_news_content import display_sections
    from ..services.report_assembly import display_yesterday
    return {
        "id": v.id, "report_date": v.report_date, "version_no": v.version_no,
        "is_primary": v.is_primary, "status": v.status, "title": v.title,
        "sections": display_yesterday(mr, v, display_sections(mr, v)), "content_md": v.content_md,
        "window_start": v.window_start, "window_end": v.window_end,
        "snapshot_id": v.snapshot_id,
        "generation_mode": v.generation_mode, "created_at": v.created_at,

    }


@router.get("/report")
def get_report(
    report_date: str | None = None,
    version_no: int | None = None,
    scope: Literal["today"] | None = None,
    mr: Session = Depends(get_mr_session),
) -> dict | None:
    """当日及默认查询允许空结果，指定日期或版本不存在时返回 404。"""
    if scope == "today":
        if report_date is not None or version_no is not None:
            raise DomainError("当日查询不能同时指定报告日或版本", code="invalid_report_scope", status_code=422)
        report_date = _beijing_now().date().isoformat()
    q = select(ReportVersion).where(ReportVersion.status == "published")
    if report_date is not None:
        q = q.where(ReportVersion.report_date == report_date)
    if version_no is not None:
        q = q.where(ReportVersion.version_no == version_no)
    if scope == "today":
        q = q.order_by(ReportVersion.version_no.desc(), ReportVersion.id.desc())
    else:
        q = q.order_by(ReportVersion.report_date.desc(), ReportVersion.id.desc())
    v = mr.scalars(q.limit(1)).first()
    if v is None:
        if scope == "today" or (report_date is None and version_no is None):
            return None
        raise NotFoundError("报告不存在")
    return _version_out(v, mr)


@router.get("/report/{version_id}/markdown")
def download_markdown(version_id: int, mr: Session = Depends(get_mr_session)) -> Response:
    """下载指定已发布版本的 Markdown：原文含已保存的依据、链接与评估原因。"""

    version = mr.get(ReportVersion, version_id)
    if version is None or version.status != "published":
        raise NotFoundError("报告不存在")
    filename = f"morning-report-{version.report_date}-v{version.version_no}.md"
    return Response(
        content=version.content_md or "",
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/history")
def history(mr: Session = Depends(get_mr_session)) -> dict:
    from ..services.report_actions import latest_per_day
    rows = latest_per_day(mr)
    return {"items": [{
        "id": v.id, "report_date": v.report_date, "version_no": v.version_no,
        "is_primary": v.is_primary, "status": v.status, "created_at": v.created_at,

    } for v in rows]}


class RegenerateIn(BaseModel):
    report_date: str | None = None
    mode: str = "reuse"  # 兼容旧客户端，统一重新生成，不再区分 full
    client_request_id: str | None = Field(default=None, min_length=1, max_length=128)
    evaluation_tier: Literal["light", "medium", "heavy"] = "light"
    skip_agent: StrictBool = False


def _accepted(run: RunRecord, mr: Session, *, reused: bool) -> dict:
    return {
        "run_id": run.id, "mode": "reuse", "status": run.status,
        "report_date": run.run_date, "version_id": published_version_id(mr, run.id),
        "evaluation_tier": run.evaluation_tier or "light", "reused": reused,
    }


@router.post("/regenerate", status_code=202)
def regenerate(body: RegenerateIn, request: Request, mr: Session = Depends(get_mr_session)) -> dict:
    """手动生成当日晨报；同一 client_request_id 的重试返回原任务。"""
    from ..services import report_service

    settings = request.app.state.mr_settings

    def fn(session, run_id):
        report_service.run_generate(
            session, run_id, settings, mode="manual",
            hub_session_factory=request.app.state.session_factory,
            mr_session_factory=request.app.state.mr_session_factory,
            clear_cache=False,
            skip_agent=body.skip_agent,
            cancel_token=request.app.state.mr_runner.token_for(run_id),
        )

    run, created = report_service.submit_manual_run(
        mr, body.report_date, _beijing_now(), body.client_request_id,
        request.app.state.mr_runner, fn, body.evaluation_tier)
    return _accepted(run, mr, reused=not created)


@router.get("/usage")
def usage(run_id: int | None = None, mr: Session = Depends(get_mr_session)) -> dict:
    q = select(TokenUsage)
    if run_id is not None:
        q = q.where(TokenUsage.run_id == run_id)
    rows = mr.execute(q.order_by(TokenUsage.id)).scalars().all()
    items = [{
        "node": r.node, "provider": r.provider, "model": r.model,
        "input_tokens": r.input_tokens, "output_tokens": r.output_tokens,
        "cache_hit_tokens": r.cache_hit_tokens, "cache_miss_tokens": r.cache_miss_tokens,
        "elapsed_ms": r.elapsed_ms, "cost_usd": r.cost_usd, "price_tier": r.price_tier,
        "created_at": r.created_at,
    } for r in rows]
    totals = {
        "input_tokens": sum(i["input_tokens"] or 0 for i in items),
        "output_tokens": sum(i["output_tokens"] or 0 for i in items),
        "elapsed_ms": sum(i["elapsed_ms"] or 0 for i in items),
        "calls": len(items),
    }
    return {"items": items, "totals": totals}
