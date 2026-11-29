"""晨报 API 路由聚合（/api/morning/*）。薄层：参数校验、调用 services、统一异常。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .deps import get_mr_session, get_mr_settings
from .logs import router as logs_router
from .news import router as news_router
from .progress import router as progress_router
from .report import router as report_router
from .runs import router as runs_router
from .status import router as status_router

morning_router = APIRouter(prefix="/api/morning", tags=["morning-report"])
morning_router.include_router(status_router)
morning_router.include_router(news_router)
morning_router.include_router(runs_router)
morning_router.include_router(report_router)
morning_router.include_router(logs_router)
morning_router.include_router(progress_router)


@morning_router.post("/runs/collect", include_in_schema=False)
@morning_router.post("/runs/generate", include_in_schema=False)
@morning_router.post("/reassemble", include_in_schema=False)
def retired_generation_endpoint() -> None:
    # 有前端构建时，显式交给宿主的 404 处理器，避免落入 SPA 挂载点的 405。
    raise HTTPException(status_code=404)


@morning_router.get("/personal_context", include_in_schema=False)
def retired_personal_context() -> None:
    raise HTTPException(status_code=404)


__all__ = ["morning_router", "get_mr_session", "get_mr_settings"]
