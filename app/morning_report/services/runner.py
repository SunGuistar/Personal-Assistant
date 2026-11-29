"""晨报任务执行器：基于 run_records 状态机的线程执行（hub TaskRunner 属于 hub 库，不混用）。

- 同 kind 仅允许一个 running/pending（DB 查询判重 + 线程锁双保险）；
- 执行函数签名为 fn(mr_session, run_id) -> summary dict；
- 异常落 run_records.error 并记 run_logs，不静默吞掉。
"""

from __future__ import annotations

import concurrent.futures
import logging
import threading
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from ...exceptions import NotFoundError
from ..models import RunLog, RunRecord, RunStage
from .cancel import CancelToken, GenerationCancelled
from .progress import ACTIVE_RUN_STATUS, PUBLISHABLE_RUN_STATUS, TERMINAL_RUN_STATUS, _now, published_version_id

logger = logging.getLogger(__name__)

RunFn = Callable[[Session, int], dict]


class MorningRunner:
    def __init__(self, session_factory: sessionmaker, max_workers: int = 2):
        self._sf = session_factory
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
        self._lock = threading.Lock()
        self._active_kinds: set[str] = set()
        self._tokens: dict[int, CancelToken] = {}  # run_id -> 取消令牌

    def _has_unfinished(self, kind: str, exclude_run_id: int | None = None) -> bool:
        q = select(RunRecord.id).where(
            RunRecord.kind == kind,
            RunRecord.status.in_(ACTIVE_RUN_STATUS),
        )
        if exclude_run_id is not None:
            q = q.where(RunRecord.id != exclude_run_id)
        with self._sf() as s:
            row = s.execute(q.limit(1)).first()
        return row is not None

    def submit(self, kind: str, run_id: int, fn: RunFn) -> bool:
        """提交执行；同 kind 已有其他未完成运行返回 False（调用方转 409）。"""

        with self._lock:
            if kind in self._active_kinds or self._has_unfinished(kind, exclude_run_id=run_id):
                return False
            self._active_kinds.add(kind)
            self._tokens[run_id] = CancelToken()
        self._pool.submit(self._wrap, kind, run_id, fn)
        return True

    def token_for(self, run_id: int) -> CancelToken | None:
        return self._tokens.get(run_id)

    def request_cancel(self, run_id: int) -> bool:
        """请求协作式取消；返回是否找到了活动令牌（幂等）。"""

        token = self._tokens.get(run_id)
        if token is None:
            return False
        token.cancel()
        return True

    def _wrap(self, kind: str, run_id: int, fn: RunFn) -> None:
        try:
            with self._sf() as s:
                fn(s, run_id)
        except Exception as exc:
            try:
                with self._sf() as s:
                    self._finish_aborted_run(s, run_id, exc)
            except Exception as storage_error:
                logger.error("晨报任务终态落库失败: kind=%s run_id=%s error_type=%s",
                             kind, run_id, type(storage_error).__name__)
        finally:
            with self._lock:
                self._active_kinds.discard(kind)
                self._tokens.pop(run_id, None)

    def _finish_aborted_run(self, session: Session, run_id: int, error: Exception) -> None:
        now = _now()
        stopped = isinstance(error, GenerationCancelled)
        reason = "用户主动停止" if stopped else f"晨报任务执行失败（{type(error).__name__}）"
        if not stopped:
            failed = session.execute(update(RunRecord).where(
                RunRecord.id == run_id, RunRecord.status.in_(PUBLISHABLE_RUN_STATUS),
            ).values(status="failed", error=reason, finished_at=now))
            if not failed.rowcount:
                # 停止请求或已提交的发布事务可能先于异常落库。
                stopped = True
                reason = "用户主动停止"
        if stopped:
            expected = ACTIVE_RUN_STATUS if isinstance(error, GenerationCancelled) else ("stopping",)
            cancelled = session.execute(update(RunRecord).where(
                RunRecord.id == run_id, RunRecord.status.in_(expected),
            ).values(status="cancelled", stop_reason=reason, finished_at=now, stopped_at=now))
            if not cancelled.rowcount:
                return

        stage_status = "cancelled" if stopped else "failed"
        stages = session.scalars(select(RunStage).where(
            RunStage.run_id == run_id, RunStage.status == "running",
        )).all()
        for stage in stages:
            stage.status = stage_status
            stage.reason = reason
            stage.finished_at = stage.last_event_at = now
        session.add(RunLog(
            run_id=run_id, stage="stop" if stopped else "generate",
            level="warning" if stopped else "error", message=reason,
            detail={"stopped_at": now, "stage_at_stop": [stage.stage for stage in stages],
                    "finished_stages_done": True} if stopped else None,
        ))
        session.commit()

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False)


def stop_generation(mr: Session, run_id: int, runner: MorningRunner) -> dict:
    """协作式停止指定 Run：置 stopping + 取消令牌；节点在安全检查点停止。

    幂等：已终态/已在停止中直接返回当前状态；与任务自然完成的竞态由状态守卫处理。
    """
    run = mr.get(RunRecord, run_id)
    if run is None:
        raise NotFoundError("运行记录不存在")
    if run.status in TERMINAL_RUN_STATUS:
        return {"run_id": run_id, "status": run.status, "version_id": published_version_id(mr, run_id),
                "note": "任务已终态，无需停止"}
    if run.status == "stopping":
        return {"run_id": run_id, "status": "stopping", "note": "已在停止中"}

    # 状态守卫：只有仍处于活动态才允许改成 stopping（防与自然完成竞态）
    res = mr.execute(
        update(RunRecord)
        .where(RunRecord.id == run_id, RunRecord.status.in_(PUBLISHABLE_RUN_STATUS))
        .values(status="stopping", stop_reason="用户主动停止")
    )
    if res.rowcount == 0:
        # 另一个停止请求或正式发布可能先提交。
        mr.rollback()
        mr.refresh(run)
        if run.status == "stopping":
            return {"run_id": run_id, "status": "stopping", "note": "已在停止中"}
        return {"run_id": run_id, "status": run.status, "version_id": published_version_id(mr, run_id),
                "note": "任务已终态，无需停止"}

    running = mr.execute(
        select(RunLog).where(RunLog.run_id == run_id).order_by(RunLog.id.desc()).limit(1)
    ).scalars().first()
    mr.add(RunLog(
        run_id=run_id, stage="stop", level="warning",
        message="收到停止请求（用户主动停止）",
        detail={"stage_at_request": running.stage if running else None},
    ))
    mr.commit()
    runner.request_cancel(run_id)
    return {"run_id": run_id, "status": "stopping"}
