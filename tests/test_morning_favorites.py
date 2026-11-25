"""按资讯条目收藏：独立条目分别管理，备注与重点持久化（隔离临时库）。"""
from sqlalchemy import select
from app.morning_report.models import NewsItem, NewsFavoriteSetting


def test_favorites_list_entries_and_edit_independently(fclient):
    sf = fclient.app.state.mr_session_factory
    with sf() as mr:
        rows = [NewsItem(run_id=i, category="ai", title=title, content_hash=key, is_important=star)
                for i, title, key, star in [(1, "old", "same", True), (2, "new", "same", True),
                                           (3, "other", "other", True), (4, "ignored", "ignored", False)]]
        rows[1].summary = "新闻摘要"
        mr.add_all(rows); mr.commit()
        first, duplicate, other, ignored = [row.id for row in rows]
    url = "/api/morning/favorites"
    items = fclient.get(url).json()["items"]
    # 同标题同链接的独立条目分别列出，不按内容合并。
    assert [item["id"] for item in items] == [other, duplicate, first]
    assert items[1]["summary"] == "新闻摘要"
    assert all(item["note"] == "" and not item["is_highlighted"] for item in items)
    assert fclient.patch(f"{url}/{first}", json={"note": "私人备注", "is_highlighted": True}).status_code == 200
    items = fclient.get(url).json()["items"]
    assert [item["id"] for item in items] == [first, other, duplicate]
    assert items[0]["note"] == "私人备注" and items[0]["is_highlighted"] is True
    assert items[2]["note"] == "" and items[2]["is_highlighted"] is False
    fclient.patch(f"{url}/{duplicate}", json={"is_highlighted": False})
    items = fclient.get(url).json()["items"]
    assert len(items) == 3 and items[0]["note"] == "私人备注"
    with sf() as mr:
        assert mr.get(NewsItem, duplicate).is_important is True
        assert len(mr.scalars(select(NewsFavoriteSetting)).all()) == 2
    for body in ({"title": "changed"}, {"category": "domestic"}, {"note": None}, {"is_highlighted": "false"}):
        assert fclient.patch(f"{url}/{first}", json=body).status_code == 422
    assert fclient.patch(f"{url}/{ignored}", json={"note": "no"}).status_code == 404
    assert fclient.patch(f"{url}/999999", json={"note": "no"}).status_code == 404
    fclient.patch(f"/api/morning/news/{first}/importance", json={"is_important": False})
    assert len(fclient.get(url).json()["items"]) == 2
    fclient.patch(f"/api/morning/news/{first}/importance", json={"is_important": True})
    restored = next(item for item in fclient.get(url).json()["items"] if item["id"] == first)
    assert restored["note"] == "私人备注" and restored["is_highlighted"] is True


def test_favorites_empty_and_no_hash_news_are_distinct(fclient):
    assert fclient.get("/api/morning/favorites").json() == {"items": []}
    with fclient.app.state.mr_session_factory() as mr:
        mr.add_all([NewsItem(run_id=1, category="domestic", title="same", is_important=True) for _ in range(2)])
        mr.commit()
    assert len(fclient.get("/api/morning/favorites").json()["items"]) == 2
