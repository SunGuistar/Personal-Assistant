# -*- coding: utf-8 -*-
"""T12 按资讯条目收藏：复用副本共享、独立条目分离、旧共享收藏拆分。"""

from __future__ import annotations

from sqlalchemy import select

from app.morning_report.adapters import NewsCandidate
from app.morning_report.models import NewsFavoriteSetting, NewsItem, ReportVersion
from app.morning_report.services import news_pipeline

DATE = "2026-11-11"
URL = "https://example.com/news"


def _item(mr, *, entry_key: str | None, run_id: int = 1, title: str = "同一资讯",
          url: str | None = URL, important: bool = False) -> int:
    item = NewsItem(run_id=run_id, category="ai", title=title, source_url=url,
                    content_hash="same", entry_key=entry_key, is_important=important)
    mr.add(item)
    mr.commit()
    return item.id


def _version(mr, ids: list[int]) -> int:
    version = ReportVersion(report_date=DATE, content_md="# 晨报", sections={
        "news_selection": {"ai": [{"id": news_id} for news_id in ids]}})
    mr.add(version)
    mr.commit()
    return version.id


def test_reused_copies_share_state_and_independent_entries_do_not(fclient):
    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        original = _item(mr, entry_key="e1")
        copy = _item(mr, entry_key="e1", run_id=2)
        independent = _item(mr, entry_key="e2", run_id=2)
        version_id = _version(mr, [original, independent])

    fclient.patch(f"/api/morning/news/{original}/importance", json={"is_important": True})
    with sf() as mr:
        assert mr.get(NewsItem, original).is_important is True
        assert mr.get(NewsItem, copy).is_important is True  # 复用副本共享星标
        assert mr.get(NewsItem, independent).is_important is False

    assert fclient.patch(f"/api/morning/favorites/{copy}", json={"note": "复用备注"}).status_code == 200
    items = fclient.get("/api/morning/favorites").json()["items"]
    assert len(items) == 1 and items[0]["entry_key"] == "e1" and items[0]["note"] == "复用备注"

    fclient.patch(f"/api/morning/news/{independent}/importance", json={"is_important": True})
    assert fclient.patch(f"/api/morning/favorites/{independent}", json={
        "note": "独立备注", "is_highlighted": True}).status_code == 200
    items = fclient.get("/api/morning/favorites").json()["items"]
    notes = {item["entry_key"]: item["note"] for item in items}
    assert notes == {"e1": "复用备注", "e2": "独立备注"}
    assert items[0]["entry_key"] == "e2" and items[0]["is_highlighted"] is True

    report_news = fclient.get(f"/api/morning/report/{version_id}/news").json()["items"]
    assert {item["id"] for item in report_news} == {original, independent}
    with sf() as mr:
        assert len(mr.scalars(select(NewsFavoriteSetting)).all()) == 2


def test_entry_without_link_can_be_favorited(fclient):
    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        news_id = _item(mr, entry_key="e-no-link", url="")
    fclient.patch(f"/api/morning/news/{news_id}/importance", json={"is_important": True})
    assert fclient.patch(f"/api/morning/favorites/{news_id}", json={
        "note": "无链接备注", "is_highlighted": True}).status_code == 200
    item = fclient.get("/api/morning/favorites").json()["items"][0]
    assert item["id"] == news_id and item["source_url"] == ""
    assert item["note"] == "无链接备注" and item["is_highlighted"] is True


def test_legacy_shared_favorite_splits_and_edits_independently(fclient):
    from app.morning_report import db

    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        first = NewsItem(run_id=1, category="ai", title="旧资讯", source_url=URL,
                         content_hash="legacy", is_important=True)
        second = NewsItem(run_id=2, category="ai", title="旧资讯", source_url=URL,
                          content_hash="legacy", is_important=True)
        mr.add_all([first, second])
        mr.flush()
        ids = [first.id, second.id]
        mr.add(NewsFavoriteSetting(news_key="hash:legacy", note="旧备注", is_highlighted=True))
        version_id = _version(mr, ids)

    db.split_legacy_favorites(fclient.app.state.mr_engine)

    with sf() as mr:
        rows = mr.scalars(select(NewsItem).order_by(NewsItem.id)).all()
        assert [row.entry_key for row in rows] == [f"news:{ids[0]}", f"news:{ids[1]}"]
        settings = {row.news_key: row for row in mr.scalars(select(NewsFavoriteSetting)).all()}
        for news_id in ids:
            setting = settings[f"entry:news:{news_id}"]
            assert setting.note == "旧备注" and setting.is_highlighted is True

    items = fclient.get("/api/morning/favorites").json()["items"]
    assert [item["id"] for item in items] == [ids[1], ids[0]]
    assert all(item["note"] == "旧备注" and item["is_highlighted"] for item in items)
    fclient.patch(f"/api/morning/favorites/{ids[0]}", json={"note": "第一条", "is_highlighted": False})
    items = fclient.get("/api/morning/favorites").json()["items"]
    assert [item["id"] for item in items] == [ids[1], ids[0]]
    assert items[0]["note"] == "旧备注" and items[1]["note"] == "第一条"
    assert len(fclient.get(f"/api/morning/report/{version_id}/news").json()["items"]) == 2


def test_collection_keys_distinguish_duplicates_and_reuse_copies(fclient, monkeypatch):
    from app.morning_report.adapters import aihot, chinanews

    def daily(day):
        return [NewsCandidate("ai", "同一条", "摘要", "AIHOT", "https://example.com/x", None,
                              "aihot", {"daily_member": True, "daily_date": day})
                for _ in range(2)]

    monkeypatch.setattr(aihot, "fetch_daily", daily)
    monkeypatch.setattr(chinanews, "fetch_hot_ranked", lambda *args, **kwargs: [])
    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        run = news_pipeline.create_collect_run(mr, DATE)
        news_pipeline.run_collect(mr, run.id)
        original = mr.scalars(select(NewsItem).where(
            NewsItem.run_id == run.id, NewsItem.category == "ai").order_by(NewsItem.id)).all()
        assert len(original) == 2
        assert original[0].entry_key and original[1].entry_key
        assert original[0].entry_key != original[1].entry_key  # 同标题同链接仍分别收录
        original[0].is_important = True
        mr.commit()
        original_keys = [row.entry_key for row in original]

        reused = news_pipeline.create_collect_run(mr, DATE)
        news_pipeline.run_collect(mr, reused.id, allow_network=False,
                                  reuse_categories={"ai": run})
        copied = mr.scalars(select(NewsItem).where(
            NewsItem.run_id == reused.id, NewsItem.category == "ai").order_by(NewsItem.id)).all()

    assert [row.entry_key for row in copied] == original_keys
    assert copied[0].is_important is True and copied[1].is_important is False