"""scraped_files 表仓储。"""

from __future__ import annotations

import aiosqlite
import json
from pathlib import Path

from server.infrastructure.repositories.base import BaseRepository
from server.infrastructure.file_journal import signature


class ScrapedFileRepository(BaseRepository):
    """已刮削文件记录表访问。"""

    async def _ensure_custom_schema(self, db: aiosqlite.Connection) -> None:
        columns = {row[1] for row in await (await db.execute("PRAGMA table_info(scraped_files)")).fetchall()}
        if columns and "target_signature" not in columns:
            await db.execute("ALTER TABLE scraped_files ADD COLUMN target_signature TEXT")

        if columns and "source_signature" not in columns:
            await db.execute("ALTER TABLE scraped_files ADD COLUMN source_signature TEXT")

    @staticmethod
    def _target_signature(path: str | None) -> str | None:
        try:
            value = signature(Path(path)) if path else None
        except OSError:
            value = None
        return json.dumps(value, sort_keys=True) if value else None

    async def can_delete_source(self, history_record_id: str, path: str) -> bool:
        row = await self.get_by_source_path(path)
        return bool(row and row["history_record_id"] == history_record_id
                    and row["source_signature"] and row["source_signature"] == self._target_signature(path))

    async def can_delete_target(self, history_record_id: str, path: str, *, allow_missing: bool = False, allow_unregistered: bool = False) -> bool:
        row = await self._fetch_one(
            "SELECT history_record_id, target_signature FROM scraped_files WHERE target_path = ? "
            "ORDER BY scraped_at DESC, rowid DESC LIMIT 1", (path,),
        )
        if row is None:
            return allow_unregistered
        if row["history_record_id"] != history_record_id:
            return False
        current = self._target_signature(path)
        return bool(row["target_signature"] and (current == row["target_signature"]
                    or (allow_missing and current is None)))

    async def upsert_record(
        self,
        *,
        record_id: str,
        source_path: str,
        target_path: str | None,
        file_size: int,
        tmdb_id: int | None,
        season: int | None,
        episode: int | None,
        title: str | None,
        scraped_at: str,
        history_record_id: str | None,
        target_signature: dict | None = None,
        source_signature: dict | None = None,
        expected_job_id: str | None = None,
    ) -> None:
        ownership = ""
        ownership_params = ()
        if expected_job_id is not None:
            ownership = "WHERE EXISTS (SELECT 1 FROM history_records WHERE id = ? AND scrape_job_id = ?)"
            ownership_params = (history_record_id, expected_job_id)
        async with self._connect() as db:
            # 使用 INSERT OR REPLACE 实现 upsert
            await db.execute(
                f"""
                INSERT OR REPLACE INTO scraped_files
                (id, source_path, target_path, file_size, tmdb_id, season, episode, title, scraped_at, history_record_id, target_signature, source_signature)
                SELECT
                    COALESCE((SELECT id FROM scraped_files WHERE source_path = ?), ?),
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                {ownership}
                """,
                (
                    source_path, record_id,
                    source_path, target_path, file_size,
                    tmdb_id, season, episode, title,
                    scraped_at, history_record_id, json.dumps(target_signature, sort_keys=True) if target_signature else self._target_signature(target_path), json.dumps(source_signature, sort_keys=True) if source_signature else None,
                ) + ownership_params,
            )
            await db.commit()

    async def update_by_history_record(
        self,
        *,
        history_record_id: str,
        source_path: str | None,
        target_path: str | None,
        file_size: int,
        tmdb_id: int | None,
        season: int | None,
        episode: int | None,
        title: str | None,
        scraped_at: str,
        target_signature: dict | None = None,
        source_signature: dict | None = None,
        expected_job_id: str | None = None,
    ) -> int:
        """把某条历史记录的登记行就地更新（重刮用），返回更新行数。

        重刮会换产物路径（甚至换源文件），若按 source_path upsert 就会多出一条登记行，
        「已刮削文件」页与删除弹窗都跟着出现重复项。这里按历史记录定位原行，id 保持不变。
        """
        ownership = ""
        ownership_params = ()
        if expected_job_id is not None:
            ownership = "AND EXISTS (SELECT 1 FROM history_records WHERE id = ? AND scrape_job_id = ?)"
            ownership_params = (history_record_id, expected_job_id)
        async with self._connect() as db:
            cursor = await db.execute(
                f"""
                UPDATE scraped_files SET
                    source_signature = CASE WHEN ? != '' THEN ? ELSE source_signature END,
                    source_path = COALESCE(NULLIF(?, ''), source_path),
                    target_path = ?, file_size = ?, tmdb_id = ?,
                    season = ?, episode = ?, title = ?, scraped_at = ?, target_signature = ?
                WHERE id = (
                    SELECT id FROM scraped_files
                    WHERE history_record_id = ?
                    ORDER BY scraped_at DESC LIMIT 1
                )
                {ownership}
                """,
                (
                    source_path or "", json.dumps(source_signature, sort_keys=True) if source_signature else None,
                    source_path or "", target_path, file_size, tmdb_id,
                    season, episode, title, scraped_at, json.dumps(target_signature, sort_keys=True) if target_signature else self._target_signature(target_path),
                    history_record_id,
                ) + ownership_params,
            )
            await db.commit()
            return cursor.rowcount or 0

    async def restore_row(self, row: dict) -> None:
        """按快照原样插回一行（撤销记录删除时恢复其文件登记）。"""
        if not row:
            return
        columns = list(row.keys())
        placeholders = ",".join("?" * len(columns))
        async with self._connect() as db:
            await db.execute(
                f"INSERT OR REPLACE INTO scraped_files ({','.join(columns)}) VALUES ({placeholders})",
                tuple(row[c] for c in columns),
            )
            await db.commit()

    async def list_by_history_record(self, history_record_id: str) -> list[aiosqlite.Row]:
        """按历史记录 ID 列出登记过的文件（源文件 / 整理后文件路径的唯一来源）。"""
        return await self._fetch_all(
            "SELECT * FROM scraped_files WHERE history_record_id = ? ORDER BY scraped_at DESC",
            (history_record_id,),
        )

    async def get_by_source_path(self, source_path: str) -> aiosqlite.Row | None:
        """Return the registration for one source path, if present."""
        return await self._fetch_one(
            "SELECT * FROM scraped_files WHERE source_path = ?",
            (source_path,),
        )

    async def list_records(
        self,
        *,
        limit: int,
        offset: int,
        search: str | None,
    ) -> tuple[list[aiosqlite.Row], int]:
        """List registrations with optional path/title search."""
        conditions: list[str] = []
        params: list[object] = []
        if search:
            conditions.append("(source_path LIKE ? OR target_path LIKE ? OR title LIKE ?)")
            pattern = f"%{search}%"
            params.extend((pattern, pattern, pattern))
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        async with self._connect() as db:
            cursor = await db.execute(
                f"SELECT COUNT(*) AS count FROM scraped_files {where}", params
            )
            row = await cursor.fetchone()
            total = int(row["count"]) if row else 0
            cursor = await db.execute(
                f"""
                SELECT * FROM scraped_files {where}
                ORDER BY scraped_at DESC
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            )
            return list(await cursor.fetchall()), total

    async def delete_records(self, ids: list[str]) -> int:
        """Delete registrations by their IDs."""
        if not ids:
            return 0
        placeholders = ",".join("?" * len(ids))
        return await self._execute(
            f"DELETE FROM scraped_files WHERE id IN ({placeholders})",
            tuple(ids),
        )

    async def clear_all(self) -> int:
        """Delete all registrations."""
        return await self._execute("DELETE FROM scraped_files")

    async def detach_removed_paths(self, history_id: str, paths: list[str]) -> None:
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            for path in paths:
                await db.execute("DELETE FROM media_versions WHERE target_path = ? AND EXISTS "
                                 "(SELECT 1 FROM scraped_files WHERE history_record_id = ? AND target_path = ?)",
                                 (path, history_id, path))
                await db.execute("UPDATE scraped_files SET source_signature = NULL "
                                 "WHERE history_record_id = ? AND source_path = ?", (history_id, path))
                await db.execute("UPDATE scraped_files SET target_path = NULL, target_signature = NULL "
                                 "WHERE history_record_id = ? AND target_path = ?", (history_id, path))
            await db.execute("DELETE FROM scraped_files WHERE history_record_id = ? "
                             "AND source_signature IS NULL AND target_path IS NULL", (history_id,))
            await db.commit()

    async def delete_by_any_paths(self, paths: list[str]) -> int:
        """按源路径或产物路径删除登记行。

        删掉产物时传进来的是 target_path，只用 source_path 匹配会留下失效登记，
        导致同一个源文件再扫到时被判为已处理而跳过。
        """
        if not paths:
            return 0

        placeholders = ",".join("?" * len(paths))
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                f"DELETE FROM scraped_files WHERE source_path IN ({placeholders})"
                f" OR target_path IN ({placeholders})",
                tuple(paths) + tuple(paths),
            )
            deleted = cursor.rowcount
            cursor = await db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'media_versions'"
            )
            if await cursor.fetchone() is not None:
                await db.execute(
                    f"DELETE FROM media_versions WHERE target_path IN ({placeholders})",
                    tuple(paths),
                )
            await db.commit()
            return deleted
