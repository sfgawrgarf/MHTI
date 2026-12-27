"""SQLite 仓储基类 - 统一连接获取。

默认走全局连接池（server.infrastructure.db）；显式传入 db_path（测试/独立库场景）
时直连该文件，并将连接行为对齐连接池（PRAGMA 配置 + Row 工厂）。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import os
from pathlib import Path
from typing import AsyncGenerator

import aiosqlite

from server.infrastructure.db import connection as db_conn
from server.infrastructure.db import db_context
from server.infrastructure.db.connection import db_connection

def escape_like(value: str) -> str:
    """Escape SQLite LIKE wildcards so user search terms match literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class BaseRepository:
    """SQLite 仓储基类。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = db_path
        self._schema_ready = False
        self._validated_schema_key: tuple[str, int, int] | None = None

    def _effective_db_path(self) -> Path:
        return Path(self._db_path) if self._db_path is not None else db_conn.DATABASE_PATH

    def _schema_cache_key(self) -> tuple[str, int, int] | None:
        target = self._effective_db_path()
        try:
            resolved = target.resolve()
            st = os.stat(resolved)
        except OSError:
            return None
        if st.st_size <= 0:
            return None
        return (str(resolved), st.st_dev, st.st_ino)

    def _is_schema_validated(self) -> bool:
        key = self._schema_cache_key()
        return key is not None and self._validated_schema_key == key

    def _mark_schema_validated(self) -> None:
        self._validated_schema_key = self._schema_cache_key()

    async def _ensure_custom_schema(self, db: aiosqlite.Connection) -> None:
        """自定义路径首次连接时建表；默认无表，由子类覆盖。"""

    @asynccontextmanager
    async def _connect(self) -> AsyncGenerator[aiosqlite.Connection, None]:
        if self._db_path is None:
            async with db_context() as db:
                yield db
            return

        db_path = Path(self._db_path)
        is_custom_db = db_path.resolve() != db_conn.DATABASE_PATH.resolve()
        if is_custom_db:
            db_path.parent.mkdir(parents=True, exist_ok=True)
        async with db_connection(db_path) as db:
            db.row_factory = aiosqlite.Row
            if is_custom_db and not self._schema_ready:
                await self._ensure_custom_schema(db)
                await db.commit()
                self._schema_ready = True
            yield db

    async def ensure_schema(self) -> None:
        """确保连接与自定义路径下的表结构就绪。"""
        if self._is_schema_validated():
            return
        async with self._connect():
            pass
        self._mark_schema_validated()

    async def _fetch_one(self, sql: str, params: tuple = ()) -> aiosqlite.Row | None:
        async with self._connect() as db:
            cursor = await db.execute(sql, params)
            return await cursor.fetchone()

    async def _fetch_all(self, sql: str, params: tuple = ()) -> list[aiosqlite.Row]:
        async with self._connect() as db:
            cursor = await db.execute(sql, params)
            return list(await cursor.fetchall())

    async def _execute(self, sql: str, params: tuple = ()) -> int:
        async with self._connect() as db:
            cursor = await db.execute(sql, params)
            await db.commit()
            return cursor.rowcount
