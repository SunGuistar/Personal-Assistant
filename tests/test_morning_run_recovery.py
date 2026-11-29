"""T03 断线重试与任务找回：同次提交重放、独立提交冲突、跨午夜发现。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest
from sqlalchemy import select

from app.morning_report.api import report
from app.morning_report.models import ReportVersion, RunRecord

CST = timezone(timedelta(hours=8))


def _accepted_at(monkeypatch, instant: datetime) -> None:
    monkeypatch.setattr(report, "_beijing_now", lambda: instant)


def _post(fclient, **body):
    return fclient.post("/api/morning/regenerate", json=body)


def _stub_submit(fclient, monkeypatch, results: list[bool] | None = None) -> list[int]:
    """替换 Runner 提交，记录 run_id；results 依序返回（默认全部成功）。"""

    submitted: list[int] = []
    outcome = iter(results) if results is not None else None

    def submit(kind, run_id, fn):
        submitted.append(run_id)
        return next(outcome) if outcome is not None else True

    monkeypatch.setattr(fclient.app.state.mr_runner, "submit", submit)
    return submitted


def test_retry_while_active_returns_original_task(fclient, monkeypatch):
    _accepted_at(monkeypatch, datetime(2026, 11, 24, 10, 0, tzinfo=CST))
    submitted = _stub_submit(fclient, monkeypatch)

    first = _post(fclient, client_request_id="submit-1")
    again = _post(fclient, client_request_id="submit-1")

    assert first.status_code == again.status_code == 202
    assert first.json()["run_id"] == again.json()["run_id"]
    assert first.json()["reused"] is False and again.json()["reused"] is True
    assert submitted == [first.json()["run_id"]]
    with fclient.app.state.mr_session_factory() as session:
        assert len(session.scalars(select(RunRecord)).all()) == 1


def test_concurrent_retry_cannot_replay_rejected_submission(fclient, monkeypatch):
    entered = Event()
    release = Event()

    def reject_submission(*args):
        entered.set()
        assert release.wait(10)
        return False

    monkeypatch.setattr(fclient.app.state.mr_runner, "submit", reject_submission)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_post, fclient, client_request_id="rejected")
        assert entered.wait(10)
        retry = pool.submit(_post, fclient, client_request_id="rejected")
        try:
            retry.result(timeout=1)
        except TimeoutError:
            pass
        finally:
            release.set()
        assert first.result(timeout=10).status_code == 409
        assert retry.result(timeout=10).status_code == 409


def test_retry_after_publish_returns_task_and_version(fclient, monkeypatch):
    _accepted_at(monkeypatch, datetime(2026, 11, 24, 10, 0, tzinfo=CST))
    _stub_submit(fclient, monkeypatch)
    run_id = _post(fclient, client_request_id="submit-2").json()["run_id"]

    with fclient.app.state.mr_session_factory() as session:
        run = session.get(RunRecord, run_id)
        run.status = "success"
        session.add(ReportVersion(run_id=run_id, report_date="2026-11-24", version_no=1,
                                  status="published", sections={}, content_md="# 晨报"))
        session.commit()
        version_id = session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run_id))

    replay = _post(fclient, client_request_id="submit-2")
    data = replay.json()
    assert replay.status_code == 202
    assert data["run_id"] == run_id and data["reused"] is True
    assert data["status"] == "success" and data["version_id"] == version_id
    with fclient.app.state.mr_session_factory() as session:
        assert len(session.scalars(select(RunRecord)).all()) == 1
        assert len(session.scalars(select(ReportVersion)).all()) == 1


def test_independent_submission_conflicts_without_changing_original(fclient, monkeypatch):
    _accepted_at(monkeypatch, datetime(2026, 11, 24, 10, 0, tzinfo=CST))
    submitted = _stub_submit(fclient, monkeypatch, results=[True, False])

    original_id = _post(fclient, client_request_id="tab-a").json()["run_id"]
    with fclient.app.state.mr_session_factory() as session:
        run = session.get(RunRecord, original_id)
        before = (run.run_date, run.status, run.window_start, run.window_end,
                  run.client_request_id, run.created_at)

    conflict = _post(fclient, client_request_id="tab-b")
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "task_conflict"
    # 冲突请求只尝试占用，不保留本次运行记录，也不触碰原任务。
    assert submitted[0] == original_id and len(submitted) == 2

    with fclient.app.state.mr_session_factory() as session:
        rows = session.scalars(select(RunRecord)).all()
        assert [row.id for row in rows] == [original_id]
        run = rows[0]
        assert (run.run_date, run.status, run.window_start, run.window_end,
                run.client_request_id, run.created_at) == before


def test_retry_after_midnight_replays_original_task(fclient, monkeypatch):
    accepted = datetime(2026, 11, 24, 23, 59, tzinfo=CST)
    _accepted_at(monkeypatch, accepted)
    submitted = _stub_submit(fclient, monkeypatch)

    first = _post(fclient, report_date="2026-11-24", client_request_id="midnight-1")
    assert first.status_code == 202
    run_id = first.json()["run_id"]

    _accepted_at(monkeypatch, accepted + timedelta(minutes=2))
    replay = _post(fclient, report_date="2026-11-24", client_request_id="midnight-1")
    assert replay.status_code == 202 and replay.json()["run_id"] == run_id
    assert replay.json()["report_date"] == "2026-11-24"

    new_submission = _post(fclient, report_date="2026-11-24", client_request_id="midnight-2")
    assert new_submission.status_code == 422
    assert new_submission.json()["detail"]["code"] == "invalid_report_date"
    assert submitted == [run_id]
    with fclient.app.state.mr_session_factory() as session:
        assert len(session.scalars(select(RunRecord)).all()) == 1


@pytest.mark.parametrize("value", ["", "x" * 129])
def test_invalid_client_request_id_creates_no_task(fclient, monkeypatch, value):
    _accepted_at(monkeypatch, datetime(2026, 11, 24, 10, 0, tzinfo=CST))
    submitted = _stub_submit(fclient, monkeypatch)

    response = _post(fclient, client_request_id=value)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "validation_error"
    assert submitted == []
    with fclient.app.state.mr_session_factory() as session:
        assert session.scalars(select(RunRecord)).all() == []


def test_active_progress_finds_cross_midnight_task(fclient):
    with fclient.app.state.mr_session_factory() as session:
        run = RunRecord(run_date="2026-11-24", kind="generate", status="running")
        session.add(run)
        session.commit()
        run_id = run.id

    snapshot = fclient.get("/api/morning/progress/active").json()
    assert snapshot["active"] is True
    assert snapshot["run"]["id"] == run_id and snapshot["run"]["run_date"] == "2026-11-24"


def test_active_progress_prefers_running_over_today_result(fclient):
    today = datetime.now(CST).date().isoformat()
    with fclient.app.state.mr_session_factory() as session:
        finished = RunRecord(run_date=today, kind="generate", status="success")
        running = RunRecord(run_date="2026-11-24", kind="generate", status="running")
        session.add_all([finished, running])
        session.commit()
        running_id = running.id

    snapshot = fclient.get("/api/morning/progress/active").json()
    assert snapshot["active"] is True and snapshot["run"]["id"] == running_id


def test_migration_adds_client_request_id_to_existing_runs(tmp_path):
    from sqlalchemy import inspect, text

    from app.morning_report import db

    engine = db.make_engine(tmp_path / "old.db")
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE run_records (id INTEGER PRIMARY KEY, run_date TEXT NOT NULL, "
            "kind TEXT NOT NULL, status TEXT NOT NULL)"
        ))
        conn.execute(text("INSERT INTO run_records VALUES (1, '2026-11-24', 'generate', 'success')"))
        conn.execute(text("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT)"))
        for version in (1, 2, 3, 4, 5):
            conn.execute(text("INSERT INTO schema_migrations (version) VALUES (:v)"), {"v": version})

    assert db.run_migrations(engine) == [6, 7, 8, 9, 10]
    assert db.run_migrations(engine) == []
    with engine.connect() as conn:
        assert conn.execute(text("SELECT client_request_id FROM run_records WHERE id = 1")).one() == (None,)
    indexes = {index["name"] for index in inspect(engine).get_indexes("run_records")}
    assert "ix_run_records_client_request_id" in indexes
    engine.dispose()


def test_migration_does_not_mark_missing_run_table_as_upgraded(tmp_path):
    from sqlalchemy import text
    from sqlalchemy.exc import NoSuchTableError

    from app.morning_report import db

    engine = db.make_engine(tmp_path / "incomplete.db")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT)"))
            conn.execute(text("INSERT INTO schema_migrations (version) VALUES (1), (2), (3), (4), (5)"))

        with pytest.raises(NoSuchTableError):
            db.run_migrations(engine)

        assert db.current_version(engine) == 5
    finally:
        engine.dispose()
