"""晨报独立 SQLite：engine、Base 与轻量迁移器。

hub.db 走 Alembic（AGENTS §2）；晨报库是独立新库，使用本模块内置迁移器：
schema_migrations 版本表 + 有序迁移步骤（后续阶段追加步骤，禁止修改已发布步骤）。
"""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, select, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

logger = logging.getLogger(__name__)


class MRBase(DeclarativeBase):
    pass


def make_engine(db_path: Path | str) -> object:
    return create_engine(f"sqlite:///{Path(db_path)}", connect_args={"check_same_thread": False})


def make_session_factory(engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def _migrations_table(meta: MetaData) -> Table:
    return Table(
        "schema_migrations",
        meta,
        Column("version", Integer, primary_key=True),
        Column("applied_at", String),
    )


# 迁移步骤：(version, name, apply_fn(engine))；apply_fn 用 MRBase.metadata.create_all 起步，
# 后续阶段只做追加式步骤（新表/新列），不回改历史步骤。
def _v1_init(engine) -> None:
    from . import models  # noqa: F401  确保所有表注册到 MRBase.metadata

    MRBase.metadata.create_all(engine)


def _v2_run_stages(engine) -> None:
    from . import models  # noqa: F401  RunStage 注册到 metadata

    from sqlalchemy import inspect

    run_stages = MRBase.metadata.tables.get("run_stages")
    if run_stages is not None and not inspect(engine).has_table("run_stages"):
        run_stages.create(engine)


def _v3_stop_fields(engine) -> None:
    from sqlalchemy import inspect, text

    cols = {c["name"] for c in inspect(engine).get_columns("run_records")}
    with engine.begin() as conn:
        if "stop_reason" not in cols:
            conn.execute(text("ALTER TABLE run_records ADD COLUMN stop_reason TEXT"))
        if "stopped_at" not in cols:
            conn.execute(text("ALTER TABLE run_records ADD COLUMN stopped_at TEXT"))


def _v4_news_importance(engine) -> None:
    from sqlalchemy import inspect

    cols = {c["name"] for c in inspect(engine).get_columns("news_items")}
    if "is_important" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE news_items ADD COLUMN is_important BOOLEAN NOT NULL DEFAULT 0"))


def _v5_news_favorite_settings(engine) -> None:
    from .models import NewsFavoriteSetting

    NewsFavoriteSetting.__table__.create(engine, checkfirst=True)


def _v6_run_client_request_id(engine) -> None:
    from sqlalchemy import inspect

    cols = {c["name"] for c in inspect(engine).get_columns("run_records")}
    with engine.begin() as conn:
        if "client_request_id" not in cols:
            conn.execute(text("ALTER TABLE run_records ADD COLUMN client_request_id VARCHAR(128)"))
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_run_records_client_request_id "
            "ON run_records (client_request_id)"
        ))


def _v7_personal_context_cache(engine) -> None:
    from .models import PersonalContextCache

    PersonalContextCache.__table__.create(engine, checkfirst=True)


def _v8_run_evaluation_tier(engine) -> None:
    from sqlalchemy import inspect

    inspector = inspect(engine)
    if not inspector.has_table("run_records"):
        return
    cols = {c["name"] for c in inspector.get_columns("run_records")}
    if "evaluation_tier" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE run_records ADD COLUMN evaluation_tier VARCHAR(8)"))


def _v9_community_search_cache(engine) -> None:
    from .models import CommunitySearchCache

    CommunitySearchCache.__table__.create(engine, checkfirst=True)


def split_legacy_favorites(engine) -> None:
    """旧共享收藏按资讯条目拆分：每条继承原收藏、备注与重点，随后独立修改。"""

    from sqlalchemy import inspect

    inspector = inspect(engine)
    if not inspector.has_table("news_items"):
        return
    with engine.begin() as conn:
        conn.execute(text("UPDATE news_items SET entry_key = 'news:' || id WHERE entry_key IS NULL"))
        if not inspector.has_table("news_favorite_settings"):
            return
        columns = {c["name"] for c in inspector.get_columns("news_items")}
        if "content_hash" in columns:
            conn.execute(text(
                "INSERT OR IGNORE INTO news_favorite_settings "
                "(news_key, note, is_highlighted, created_at, updated_at) "
                "SELECT 'entry:' || n.entry_key, s.note, s.is_highlighted, s.created_at, s.updated_at "
                "FROM news_items n JOIN news_favorite_settings s "
                "ON s.news_key = 'hash:' || n.content_hash "
                "WHERE n.content_hash IS NOT NULL AND n.entry_key IS NOT NULL"
            ))
        conn.execute(text(
            "INSERT OR IGNORE INTO news_favorite_settings "
            "(news_key, note, is_highlighted, created_at, updated_at) "
            "SELECT 'entry:' || n.entry_key, s.note, s.is_highlighted, s.created_at, s.updated_at "
            "FROM news_items n JOIN news_favorite_settings s ON s.news_key = 'id:' || n.id "
            "WHERE n.entry_key IS NOT NULL"
        ))


def _v10_news_entry_keys(engine) -> None:
    from sqlalchemy import inspect

    inspector = inspect(engine)
    if not inspector.has_table("news_items"):
        return
    columns = {c["name"] for c in inspector.get_columns("news_items")}
    with engine.begin() as conn:
        if "entry_key" not in columns:
            conn.execute(text("ALTER TABLE news_items ADD COLUMN entry_key VARCHAR(64)"))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_news_items_entry_key ON news_items (entry_key)"))
    split_legacy_favorites(engine)


MIGRATIONS: list[tuple[int, str, object]] = [
    (1, "init_core_tables", _v1_init),
    (2, "run_stages", _v2_run_stages),
    (3, "stop_fields", _v3_stop_fields),
    (4, "news_importance", _v4_news_importance),
    (5, "news_favorite_settings", _v5_news_favorite_settings),
    (6, "run_client_request_id", _v6_run_client_request_id),
    (7, "personal_context_cache", _v7_personal_context_cache),
    (8, "run_evaluation_tier", _v8_run_evaluation_tier),
    (9, "community_search_cache", _v9_community_search_cache),
    (10, "news_entry_keys", _v10_news_entry_keys),
]


def run_migrations(engine) -> list[int]:
    """按序应用未执行的迁移；返回本次应用的版本号列表（幂等）。"""

    applied: list[int] = []
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT)"
        ))
        done = {row[0] for row in conn.execute(text("SELECT version FROM schema_migrations"))}
    for version, name, fn in MIGRATIONS:
        if version in done:
            continue
        logger.info("晨报库迁移 %s (v%d) 应用", name, version)
        # 每一步自行开启连接执行 DDL，版本记录单独提交，避免上一版本
        # 的未提交版本号写入持有 SQLite 写锁，阻塞下一步迁移。
        fn(engine)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO schema_migrations (version, applied_at) VALUES (:v, datetime('now'))"),
                {"v": version},
            )
        applied.append(version)
    if applied:
        logger.info("晨报库迁移完成: %s", applied)
    return applied


def current_version(engine) -> int:
    with engine.connect() as conn:
        try:
            row = conn.execute(select(text("MAX(version)")).select_from(text("schema_migrations"))).first()
        except Exception:
            return 0
    return row[0] or 0
