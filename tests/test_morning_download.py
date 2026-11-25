# -*- coding: utf-8 -*-
"""T11 指定历史版本 Markdown 下载与历史读取。"""

from __future__ import annotations

from app.morning_report.models import ReportVersion

DATE = "2026-11-03"


def _version(fclient, *, version_no: int, content: str, status: str = "published",
             date: str = DATE) -> int:
    with fclient.app.state.mr_session_factory() as mr:
        version = ReportVersion(
            report_date=date, version_no=version_no, status=status,
            title=f"晨报 {date} v{version_no}", sections={}, content_md=content,
            window_start="2026-11-02T00:00:00+08:00", window_end="2026-11-03T00:00:00+08:00",
            snapshot_id=f"snap-{date}-{version_no}")
        mr.add(version)
        mr.commit()
        return version.id


def test_download_contains_saved_evidence_links_and_evaluation(fclient):
    content = "\n".join([
        "# 今日晨报：2026-11-03",
        "## 三、今日建议",
        "1. **确认英语计划**（去向：每日计划）",
        "   - 依据：长期计划搁置",
        "   - 评估：评估发现事实错误 — 与记录冲突",
        "   - 依据记录：daily_tasks:1「准备口语考试」（未完成，2026-11-03）",
        "   - 社区参考：[社区讨论](https://bbs.example.com/1)",
    ])
    version_id = _version(fclient, version_no=1, content=content)

    response = fclient.get(f"/api/morning/report/{version_id}/markdown")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert response.headers["content-disposition"] == (
        'attachment; filename="morning-report-2026-11-03-v1.md"')
    assert response.text == content
    for fragment in ("依据记录：daily_tasks:1", "https://bbs.example.com/1", "评估发现事实错误"):
        assert fragment in response.text


def test_history_lists_latest_and_specific_version_download_is_exact(fclient):
    first = _version(fclient, version_no=1, content="# 第一版\n旧内容")
    second = _version(fclient, version_no=2, content="# 第二版\n新内容")

    history = fclient.get("/api/morning/history").json()["items"]
    assert len(history) == 1 and history[0]["version_no"] == 2
    assert fclient.get("/api/morning/report", params={
        "report_date": DATE, "version_no": 1}).json()["id"] == first
    assert fclient.get("/api/morning/report", params={
        "report_date": DATE, "version_no": 2}).json()["id"] == second

    assert fclient.get(f"/api/morning/report/{first}/markdown").text.startswith("# 第一版")
    assert fclient.get(f"/api/morning/report/{second}/markdown").text.startswith("# 第二版")


def test_old_version_without_evidence_downloads_as_published(fclient):
    old = "# 旧版晨报\n\n## 三、我的昨日\n旧内容\n"
    old_id = _version(fclient, version_no=1, content=old, date="2026-11-01")
    newest = _version(fclient, version_no=2, content="# 新版\n- 依据记录：daily_tasks:1", date=DATE)

    response = fclient.get(f"/api/morning/report/{old_id}/markdown")
    assert response.status_code == 200 and response.text == old
    assert "社区参考" not in response.text and "依据记录" not in response.text
    assert fclient.get(f"/api/morning/report/{newest}/markdown").status_code == 200


def test_unknown_or_unpublished_version_returns_404(fclient):
    blocked = _version(fclient, version_no=1, content="# 未发布", status="blocked")
    assert fclient.get("/api/morning/report/999999/markdown").status_code == 404
    assert fclient.get(f"/api/morning/report/{blocked}/markdown").status_code == 404