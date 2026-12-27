"""history_records 表仓储。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import aiosqlite

from server.infrastructure.repositories.base import BaseRepository, escape_like
from server.infrastructure.manual_outcomes import archive_manual_outcomes
from server.models.history import HistoryConflictType, HistoryRecordCreate, TaskStatus

_LIST_RECORD_COLUMNS = (
    "id, display_id, task_name, folder_path, executed_at, status, source, "
    "total_files, success_count, failed_count, duration_seconds, started_at, "
    "error_message, manual_job_id, scrape_job_id, title, tmdb_id, "
    "season_number, episode_number, timeout_step, timeout_seconds"
)
_SQLITE_IN_BATCH_SIZE = 900

_HISTORY_RECORDS_DDL = """
    CREATE TABLE IF NOT EXISTS history_records (
        id TEXT PRIMARY KEY,
        display_id INTEGER,
        task_name TEXT NOT NULL,
        folder_path TEXT NOT NULL,
        executed_at TEXT NOT NULL,
        status TEXT NOT NULL,
        source TEXT DEFAULT 'manual',
        total_files INTEGER NOT NULL,
        success_count INTEGER NOT NULL,
        failed_count INTEGER NOT NULL,
        duration_seconds REAL NOT NULL,
        error_message TEXT,
        manual_job_id INTEGER,
        scrape_job_id TEXT,
        file_fingerprint TEXT,
        title TEXT,
        original_title TEXT,
        plot TEXT,
        tags TEXT,
        cover_url TEXT,
        poster_url TEXT,
        thumb_url TEXT,
        release_date TEXT,
        rating REAL,
        votes INTEGER,
        translator TEXT,
        scrape_logs TEXT,
        conflict_type TEXT,
        conflict_data TEXT,
        season_number INTEGER,
        episode_number INTEGER,
        tmdb_id INTEGER,  -- 已确定的 TMDB ID（重试时直接沿用）
        episode_title TEXT,
        episode_overview TEXT,
        episode_still_url TEXT,
        episode_air_date TEXT,
        started_at TEXT,  -- 本次执行开始时间（running 期间前端据此实时计时）
        timeout_step TEXT,  -- 超时停在哪一步
        timeout_seconds INTEGER  -- 超时阈值（秒）
    )
"""

# 旧库缺失列迁移清单
_MIGRATION_COLUMNS = [
    ("display_id", "INTEGER"),
    ("manual_job_id", "INTEGER"),
    ("title", "TEXT"),
    ("original_title", "TEXT"),
    ("plot", "TEXT"),
    ("tags", "TEXT"),
    ("cover_url", "TEXT"),
    ("poster_url", "TEXT"),
    ("thumb_url", "TEXT"),
    ("release_date", "TEXT"),
    ("rating", "REAL"),
    ("votes", "INTEGER"),
    ("translator", "TEXT"),
    ("scrape_logs", "TEXT"),
    ("conflict_type", "TEXT"),
    ("conflict_data", "TEXT"),
    # 季/集信息
    ("season_number", "INTEGER"),
    ("episode_number", "INTEGER"),
    ("episode_title", "TEXT"),
    ("episode_overview", "TEXT"),
    ("episode_still_url", "TEXT"),
    ("episode_air_date", "TEXT"),
    ("source", "TEXT DEFAULT 'manual'"),
    ("scrape_job_id", "TEXT"),
    ("file_fingerprint", "TEXT"),  # 文件指纹，用于去重
    ("started_at", "TEXT"),  # 本次执行开始时间，running 期间供前端实时计时
    ("timeout_step", "TEXT"),  # 超时停在哪一步
    ("timeout_seconds", "INTEGER"),  # 超时阈值（秒）
    ("tmdb_id", "INTEGER"),  # 已确定的 TMDB ID（重试时直接沿用）
]


class HistoryRepository(BaseRepository):
    """刮削历史记录表访问。"""

    async def summary(self, start: str, end: str, offset_minutes: int, server_offset_minutes: int) -> dict:
        async with self._connect() as db:
            await db.execute("BEGIN")
            cursor = await db.execute("SELECT COUNT(*), COALESCE(SUM(status = 'success'), 0), COALESCE(SUM(status = 'failed'), 0) FROM history_records")
            counts = await cursor.fetchone()
            cursor = await db.execute(
                """SELECT day, COUNT(*) FROM (
                    SELECT date(julianday(executed_at) + ? / 1440.0 -
                        CASE WHEN instr(substr(executed_at, 11), '+') > 0
                                  OR instr(substr(executed_at, 11), '-') > 0
                                  OR executed_at LIKE '%Z' THEN 0 ELSE ? / 1440.0 END) AS day
                    FROM history_records
                ) WHERE day >= ? AND day <= ? GROUP BY day""",
                (offset_minutes, server_offset_minutes, start, end),
            )
            days = {row[0]: row[1] for row in await cursor.fetchall()}
            return {"total": counts[0], "success": counts[1], "failed": counts[2], "days": days}

    async def _ensure_custom_schema(self, db: aiosqlite.Connection) -> None:
        await db.execute(_HISTORY_RECORDS_DDL)
        await db.commit()

    async def ensure_schema(self) -> None:
        """兼容旧数据库：补齐缺失列（幂等）。"""
        if self._is_schema_validated():
            return
        async with self._connect() as db:
            async with db.execute("PRAGMA table_info(history_records)") as cursor:
                columns = {row[1] for row in await cursor.fetchall()}
            if not columns:
                return
            altered = False
            for col_name, col_type in _MIGRATION_COLUMNS:
                if col_name not in columns:
                    await db.execute(
                        f"ALTER TABLE history_records ADD COLUMN {col_name} {col_type}"
                    )
                    altered = True
            if altered:
                await db.commit()
        self._mark_schema_validated()

    async def insert_record(
        self,
        record_id: str,
        data: HistoryRecordCreate,
        *,
        executed_at: str,
        conflict_data_json: str | None,
        scrape_logs_json: str | None,
        started_at: datetime | None = None,
    ) -> int:
        """插入历史记录，返回分配的 display_id。"""
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            # 获取下一个 display_id
            cursor = await db.execute(
                "SELECT COALESCE(MAX(display_id), 0) + 1 FROM history_records"
            )
            row = await cursor.fetchone()
            display_id = row[0] if row else 1

            await db.execute(
                """
                INSERT INTO history_records
                (id, display_id, task_name, folder_path, executed_at, status, source, total_files,
                 success_count, failed_count, duration_seconds, error_message,
                 manual_job_id, scrape_job_id, file_fingerprint, conflict_type, conflict_data, scrape_logs,
                 started_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record_id,
                    display_id,
                    data.task_name,
                    data.folder_path,
                    executed_at,
                    data.status.value,
                    data.source.value,
                    data.total_files,
                    data.success_count,
                    data.failed_count,
                    data.duration_seconds,
                    data.error_message,
                    data.manual_job_id,
                    data.scrape_job_id,
                    data.file_fingerprint,
                    data.conflict_type.value if data.conflict_type else None,
                    conflict_data_json,
                    scrape_logs_json,
                    started_at.isoformat() if started_at else None,
                ),
            )
            await db.commit()

        return display_id

    async def list_records(
        self,
        limit: int = 100,
        offset: int = 0,
        manual_job_id: int | None = None,
        search: str | None = None,
        status: TaskStatus | None = None,
        conflict_type: HistoryConflictType | None = None,
    ) -> tuple[list[aiosqlite.Row], int]:
        """分页列出记录。

        优化策略：
        - 仅投影列表所需的标量字段，跳过大字段 scrape_logs / conflict_data / plot
        - 第一页使用快速模式，避免 COUNT 查询
        - 后续页面使用 COUNT 查询确保分页正确
        """
        conditions = []
        params = []
        if manual_job_id is not None:
            conditions.append("manual_job_id = ?")
            params.append(manual_job_id)
        if search:
            # 搜索 title, folder_path, task_name（转义 LIKE 通配符）
            conditions.append(
                "(title LIKE ? ESCAPE '\\' OR folder_path LIKE ? ESCAPE '\\' OR task_name LIKE ? ESCAPE '\\')"
            )
            search_pattern = f"%{escape_like(search)}%"
            params.extend([search_pattern, search_pattern, search_pattern])
        if status is not None:
            conditions.append("status = ?")
            params.append(status.value)
        if conflict_type is not None:
            conditions.append("conflict_type = ?")
            params.append(conflict_type.value)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        async with self._connect() as db:
            # 优化：第一页且无筛选条件时使用快速模式
            is_first_page = offset == 0
            has_filters = bool(conditions)

            if is_first_page and not has_filters:
                # 快速模式：第一页且无筛选时，假设 total 足够大
                # 多查一条判断是否有更多数据
                cursor = await db.execute(
                    f"""
                    SELECT {_LIST_RECORD_COLUMNS} FROM history_records
                    ORDER BY executed_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    [limit + 1, offset],
                )
                rows = await cursor.fetchall()

                # 判断是否有更多数据
                records = list(rows[:limit])

                # 如果数据不足 limit+1 条，说明已经到最后一页
                if len(rows) <= limit:
                    total = len(records)
                else:
                    # 需要获取实际总数（仅当有更多数据时）
                    cursor = await db.execute(
                        "SELECT COUNT(*) as count FROM history_records"
                    )
                    row = await cursor.fetchone()
                    total = row["count"] if row else len(records)
            else:
                # 标准模式：需要 COUNT 查询
                cursor = await db.execute(
                    f"SELECT COUNT(*) as count FROM history_records {where_clause}",
                    params,
                )
                row = await cursor.fetchone()
                total = row["count"] if row else 0

                # Get records
                cursor = await db.execute(
                    f"""
                    SELECT {_LIST_RECORD_COLUMNS} FROM history_records {where_clause}
                    ORDER BY executed_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    params + [limit, offset],
                )
                rows = await cursor.fetchall()
                records = list(rows)

        return records, total

    async def get_record_raw(self, record_id: str) -> aiosqlite.Row | None:
        return await self._fetch_one(
            "SELECT * FROM history_records WHERE id = ?", (record_id,)
        )

    async def get_fingerprints(self, fingerprints: list[str]) -> set[str]:
        if not fingerprints:
            return set()

        unique_fps = list(dict.fromkeys(fingerprints))
        found: set[str] = set()
        async with self._connect() as db:
            for start in range(0, len(unique_fps), _SQLITE_IN_BATCH_SIZE):
                batch = unique_fps[start : start + _SQLITE_IN_BATCH_SIZE]
                placeholders = ",".join("?" * len(batch))
                cursor = await db.execute(
                    f"""SELECT DISTINCT file_fingerprint FROM history_records
                        WHERE file_fingerprint IN ({placeholders}) AND status = ?""",
                    (*batch, TaskStatus.SUCCESS.value),
                )
                rows = await cursor.fetchall()
                found.update(row[0] for row in rows if row[0])
        return found

    async def get_scraped_remote_sources(
        self, paths: list[str], file_ids: list[str]
    ) -> tuple[set[str], set[str]]:
        """Query successfully scraped 115 remote sources by path or file_id."""
        matched_paths: set[str] = set()
        matched_file_ids: set[str] = set()
        unique_paths = list(dict.fromkeys(p for p in paths if p))
        unique_ids = list(dict.fromkeys(fid for fid in file_ids if fid))
        if not unique_paths and not unique_ids:
            return matched_paths, matched_file_ids

        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('scrape_jobs', 'scraped_files')"
            )
            tables = {row[0] for row in await cursor.fetchall()}

            if unique_ids and "scrape_jobs" in tables:
                for start in range(0, len(unique_ids), _SQLITE_IN_BATCH_SIZE):
                    batch = unique_ids[start : start + _SQLITE_IN_BATCH_SIZE]
                    placeholders = ",".join("?" * len(batch))
                    cursor = await db.execute(
                        f"""
                        SELECT DISTINCT json_extract(j.file_locator, '$.file_id')
                        FROM history_records h
                        JOIN scrape_jobs j ON j.id = h.scrape_job_id
                        WHERE h.status = ?
                          AND json_valid(j.file_locator)
                          AND json_extract(j.file_locator, '$.file_id') IN ({placeholders})
                        """,
                        (TaskStatus.SUCCESS.value, *batch),
                    )
                    rows = await cursor.fetchall()
                    matched_file_ids.update(str(row[0]) for row in rows if row[0])

            if unique_paths:
                if "scraped_files" in tables:
                    for start in range(0, len(unique_paths), _SQLITE_IN_BATCH_SIZE):
                        batch = unique_paths[start : start + _SQLITE_IN_BATCH_SIZE]
                        placeholders = ",".join("?" * len(batch))
                        if "scrape_jobs" in tables:
                            cursor = await db.execute(
                                f"""
                                SELECT DISTINCT sf.source_path
                                FROM scraped_files sf
                                JOIN history_records h ON h.id = sf.history_record_id
                                LEFT JOIN scrape_jobs j ON j.id = h.scrape_job_id
                                WHERE h.status = ?
                                  AND sf.source_path IN ({placeholders})
                                  AND (j.file_locator IS NULL OR NOT json_valid(j.file_locator)
                                       OR json_extract(j.file_locator, '$.file_id') IS NULL)
                                """,
                                (TaskStatus.SUCCESS.value, *batch),
                            )
                        else:
                            cursor = await db.execute(
                                f"""
                                SELECT DISTINCT sf.source_path
                                FROM scraped_files sf
                                JOIN history_records h ON h.id = sf.history_record_id
                                WHERE h.status = ?
                                  AND sf.source_path IN ({placeholders})
                                """,
                                (TaskStatus.SUCCESS.value, *batch),
                            )
                        rows = await cursor.fetchall()
                        matched_paths.update(str(row[0]) for row in rows if row[0])

                for start in range(0, len(unique_paths), _SQLITE_IN_BATCH_SIZE):
                    batch = unique_paths[start : start + _SQLITE_IN_BATCH_SIZE]
                    placeholders = ",".join("?" * len(batch))
                    if "scrape_jobs" in tables:
                        cursor = await db.execute(
                            f"""
                            SELECT DISTINCT
                                CASE
                                    WHEN instr(h.folder_path, ' => ') > 0
                                        THEN substr(h.folder_path, 1, instr(h.folder_path, ' => ') - 1)
                                    ELSE h.folder_path
                                END AS src_path
                            FROM history_records h
                            LEFT JOIN scrape_jobs j ON j.id = h.scrape_job_id
                            WHERE h.status = ?
                              AND (j.file_locator IS NULL OR NOT json_valid(j.file_locator)
                                   OR json_extract(j.file_locator, '$.file_id') IS NULL)
                              AND (
                                  CASE
                                      WHEN instr(h.folder_path, ' => ') > 0
                                          THEN substr(h.folder_path, 1, instr(h.folder_path, ' => ') - 1)
                                      ELSE h.folder_path
                                  END
                              ) IN ({placeholders})
                            """,
                            (TaskStatus.SUCCESS.value, *batch),
                        )
                    else:
                        cursor = await db.execute(
                            f"""
                            SELECT DISTINCT
                                CASE
                                    WHEN instr(h.folder_path, ' => ') > 0
                                        THEN substr(h.folder_path, 1, instr(h.folder_path, ' => ') - 1)
                                    ELSE h.folder_path
                                END AS src_path
                            FROM history_records h
                            WHERE h.status = ?
                              AND (
                                  CASE
                                      WHEN instr(h.folder_path, ' => ') > 0
                                          THEN substr(h.folder_path, 1, instr(h.folder_path, ' => ') - 1)
                                      ELSE h.folder_path
                                  END
                              ) IN ({placeholders})
                            """,
                            (TaskStatus.SUCCESS.value, *batch),
                        )
                    rows = await cursor.fetchall()
                    matched_paths.update(str(row[0]) for row in rows if row[0])

        return matched_paths, matched_file_ids

    async def delete_record(self, record_id: str, *, snapshot: dict | None = None) -> bool:
        """标记历史记录为 deleted，保留审计记录和关联任务。"""
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT * FROM history_records WHERE id = ?",
                (record_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                return False

            cursor = await db.execute(
                """
                SELECT 1 FROM scrape_jobs
                WHERE status IN ('pending', 'running')
                  AND (
                      history_record_id = ?
                      OR continuation_history_id = ?
                      OR correction_history_id = ?
                      OR id = ?
                  )
                LIMIT 1
                """,
                (record_id, record_id, record_id, row['scrape_job_id']),
            )
            if row['status'] == TaskStatus.RUNNING.value or await cursor.fetchone():
                await db.rollback()
                raise ValueError("记录关联的任务仍在等待或运行中，请先取消任务")

            job_query = """SELECT * FROM scrape_jobs WHERE history_record_id = ?
                           OR continuation_history_id = ? OR id = ?"""
            job_params = (record_id, record_id, row['scrape_job_id'])
            if snapshot is not None:
                jobs = await (await db.execute(job_query, job_params)).fetchall()
                snapshot.update(records=[dict(row)], jobs=[dict(job) for job in jobs])
            cursor = await db.execute(
                """UPDATE history_records
                   SET status = ?, error_message = ?
                   WHERE id = ?""",
                (TaskStatus.DELETED.value, "用户删除", record_id),
            )
            deleted = cursor.rowcount > 0

            # 已结束或待用户处理的关联任务也保留，但同步成 deleted，避免两套状态漂移。
            await db.execute(
                """UPDATE scrape_jobs
                   SET status = ?,
                       error_message = COALESCE(error_message, ?),
                       finished_at = COALESCE(finished_at, CURRENT_TIMESTAMP)
                   WHERE (history_record_id = ?
                          OR continuation_history_id = ?
                          OR id = ?)
                     AND status NOT IN ('pending', 'running')""",
                (
                    "deleted",
                    "用户删除",
                    record_id,
                    record_id,
                    row['scrape_job_id'],
                ),
            )
            if snapshot is not None:
                jobs = await (await db.execute(job_query, job_params)).fetchall()
                history = await (await db.execute("SELECT * FROM history_records WHERE id = ?", (record_id,))).fetchone()
                snapshot['deleted_rows'] = {f"scrape_jobs:{job['id']}": dict(job) for job in jobs}
                snapshot['deleted_rows'][f"history_records:{record_id}"] = dict(history)

            await db.commit()
            return deleted

    async def list_rows_raw(self, before_days: int | None = None) -> list[dict]:
        """列出即将被清空的整行快照（撤销删除用）。

        与 ``clear_records`` 的筛选条件保持一致，保证「快照 = 会被删掉的那些行」。
        """
        async with self._connect() as db:
            if before_days is not None:
                cutoff = (datetime.now() - timedelta(days=before_days)).isoformat()
                cursor = await db.execute(
                    "SELECT * FROM history_records WHERE executed_at < ?",
                    (cutoff,),
                )
            else:
                cursor = await db.execute("SELECT * FROM history_records")
            return [dict(row) for row in await cursor.fetchall()]

    async def restore_row(self, row: dict) -> None:
        """按快照原样插回一行（撤销删除用，display_id / executed_at 均保持不变）。

        列名来自本仓储自己的 SELECT，顺序也沿用快照，因此不需要在建表语句变化时同步维护。
        """
        if not row:
            return
        columns = list(row.keys())
        placeholders = ",".join("?" * len(columns))
        async with self._connect() as db:
            await db.execute(
                f"INSERT OR REPLACE INTO history_records ({','.join(columns)}) VALUES ({placeholders})",
                tuple(row[c] for c in columns),
            )
            await db.commit()

    async def update_fields(
        self,
        record_id: str,
        status: TaskStatus | None = None,
        error_message: str | None = None,
        conflict_type: HistoryConflictType | None = None,
        conflict_data: dict | None = None,
        title: str | None = None,
        original_title: str | None = None,
        plot: str | None = None,
        poster_url: str | None = None,
        release_date: str | None = None,
        rating: float | None = None,
        tags: list[str] | None = None,
        season_number: int | None = None,
        episode_number: int | None = None,
        episode_title: str | None = None,
        episode_overview: str | None = None,
        episode_still_url: str | None = None,
        episode_air_date: str | None = None,
        duration_seconds: float | None = None,
        started_at: datetime | None = None,
        folder_path: str | None = None,
        timeout_step: str | None = None,
        timeout_seconds: int | None = None,
        tmdb_id: int | None = None,
        expected_job_id: str | None = None,
    ) -> bool:
        updates = []
        params = []

        if folder_path is not None:
            updates.append("folder_path = ?")
            params.append(folder_path)
        if status is not None:
            updates.append("status = ?")
            params.append(status.value)
        if error_message is not None:
            updates.append("error_message = ?")
            params.append(error_message)
        if conflict_type is not None:
            updates.append("conflict_type = ?")
            params.append(conflict_type.value)
        if conflict_data is not None:
            updates.append("conflict_data = ?")
            params.append(json.dumps(conflict_data, ensure_ascii=False))
        if title is not None:
            updates.append("title = ?")
            params.append(title)
        if original_title is not None:
            updates.append("original_title = ?")
            params.append(original_title)
        if plot is not None:
            updates.append("plot = ?")
            params.append(plot)
        if poster_url is not None:
            updates.append("poster_url = ?")
            params.append(poster_url)
        if release_date is not None:
            updates.append("release_date = ?")
            params.append(release_date)
        if rating is not None:
            updates.append("rating = ?")
            params.append(rating)
        if tags is not None:
            updates.append("tags = ?")
            params.append(json.dumps(tags, ensure_ascii=False))
        if season_number is not None:
            updates.append("season_number = ?")
            params.append(season_number)
        if episode_number is not None:
            updates.append("episode_number = ?")
            params.append(episode_number)
        if episode_title is not None:
            updates.append("episode_title = ?")
            params.append(episode_title)
        if episode_overview is not None:
            updates.append("episode_overview = ?")
            params.append(episode_overview)
        if episode_still_url is not None:
            updates.append("episode_still_url = ?")
            params.append(episode_still_url)
        if episode_air_date is not None:
            updates.append("episode_air_date = ?")
            params.append(episode_air_date)
        if duration_seconds is not None:
            updates.append("duration_seconds = ?")
            params.append(duration_seconds)
        if started_at is not None:
            updates.append("started_at = ?")
            params.append(started_at.isoformat())
        if timeout_step is not None:
            updates.append("timeout_step = ?")
            params.append(timeout_step)
        if timeout_seconds is not None:
            updates.append("timeout_seconds = ?")
            params.append(timeout_seconds)
        if tmdb_id is not None:
            updates.append("tmdb_id = ?")
            params.append(tmdb_id)

        if not updates:
            return False

        params.append(record_id)
        where = "id = ?"
        if expected_job_id is not None:
            where += " AND scrape_job_id = ?"
            params.append(expected_job_id)

        async with self._connect() as db:
            cursor = await db.execute(
                f"UPDATE history_records SET {', '.join(updates)} WHERE {where}",
                params,
            )
            if status is not None and cursor.rowcount:
                await db.execute(
                    """UPDATE scrape_jobs
                       SET status = ?,
                           error_message = CASE WHEN ? IS NOT NULL
                                                THEN ? ELSE error_message END,
                           finished_at = CASE WHEN ? IN ('pending', 'running')
                                              THEN finished_at
                                              ELSE COALESCE(finished_at, CURRENT_TIMESTAMP) END
                       WHERE history_record_id = ?
                         AND (id = (SELECT scrape_job_id FROM history_records WHERE id = ?)
                              OR (SELECT scrape_job_id FROM history_records WHERE id = ?) IS NULL)""",
                    (
                        status.value,
                        error_message,
                        error_message,
                        status.value,
                        record_id,
                        record_id,
                        record_id,
                    ),
                )
            await db.commit()
            return cursor.rowcount > 0

    async def clear_records(self, before_days: int | None = None, *, snapshot: dict | None = None) -> int:
        """清空历史记录并级联删除关联的 scrape_jobs。"""
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cutoff = (datetime.now() - timedelta(days=before_days)).isoformat() if before_days is not None else None
            if snapshot is not None:
                cursor = await db.execute("SELECT * FROM history_records WHERE (? IS NULL OR executed_at < ?)", (cutoff, cutoff))
                snapshot["records"] = [dict(row) for row in await cursor.fetchall()]
                cursor = await db.execute(
                    "SELECT * FROM scraped_files WHERE history_record_id IN "
                    "(SELECT id FROM history_records WHERE (? IS NULL OR executed_at < ?))", (cutoff, cutoff),
                )
                snapshot["files"] = [dict(row) for row in await cursor.fetchall()]
                cursor = await db.execute(
                    """SELECT * FROM scrape_jobs j WHERE (id IN (
                        SELECT scrape_job_id FROM history_records WHERE (? IS NULL OR executed_at < ?)
                    ) OR continuation_history_id IN (
                        SELECT id FROM history_records WHERE (? IS NULL OR executed_at < ?)
                    )) AND (? IS NULL OR NOT EXISTS (
                        SELECT 1 FROM history_records retained WHERE retained.executed_at >= ?
                        AND (retained.scrape_job_id = j.id OR retained.id = j.history_record_id
                             OR retained.id = j.continuation_history_id)
                    ))""", (cutoff,) * 6,
                )
                snapshot["jobs"] = [dict(row) for row in await cursor.fetchall()]
            if before_days is not None:
                cursor = await db.execute(
                    """
                    SELECT COUNT(DISTINCT h.id) FROM history_records h
                    LEFT JOIN scrape_jobs j
                      ON j.id = h.scrape_job_id
                      OR j.history_record_id = h.id
                      OR j.continuation_history_id = h.id
                      OR j.correction_history_id = h.id
                    WHERE h.executed_at < ?
                      AND (h.status = 'running' OR j.status IN ('pending', 'running'))
                    """,
                    (cutoff,),
                )
                active_count = (await cursor.fetchone())[0]
                if active_count:
                    raise ValueError(
                        f"待清理记录中有 {active_count} 条记录仍在处理，请先取消任务"
                    )
                await archive_manual_outcomes(db, cutoff)
                # 先删除关联的 scrape_jobs
                await db.execute(
                    """DELETE FROM scrape_jobs AS j WHERE (id IN (
                        SELECT scrape_job_id FROM history_records
                        WHERE executed_at < ? AND scrape_job_id IS NOT NULL
                    ) OR continuation_history_id IN (
                        SELECT id FROM history_records WHERE executed_at < ?
                    )) AND NOT EXISTS (
                        SELECT 1 FROM history_records retained
                        WHERE retained.executed_at >= ?
                          AND (retained.scrape_job_id = j.id
                               OR retained.id = j.history_record_id
                               OR retained.id = j.continuation_history_id)
                    )""",
                    (cutoff, cutoff, cutoff),
                )
                cursor = await db.execute(
                    "DELETE FROM history_records WHERE executed_at < ?",
                    (cutoff,),
                )
            else:
                cursor = await db.execute(
                    """
                    SELECT COUNT(DISTINCT h.id) FROM history_records h
                    LEFT JOIN scrape_jobs j
                      ON j.id = h.scrape_job_id
                      OR j.history_record_id = h.id
                      OR j.continuation_history_id = h.id
                      OR j.correction_history_id = h.id
                    WHERE h.status = 'running' OR j.status IN ('pending', 'running')
                    """
                )
                active_count = (await cursor.fetchone())[0]
                if active_count:
                    raise ValueError(
                        f"记录中有 {active_count} 条记录仍在处理，请先取消任务"
                    )
                await archive_manual_outcomes(db)
                # 先删除关联的 scrape_jobs
                await db.execute(
                    """DELETE FROM scrape_jobs WHERE id IN (
                        SELECT scrape_job_id FROM history_records WHERE scrape_job_id IS NOT NULL
                    ) OR continuation_history_id IN (
                        SELECT id FROM history_records
                    )"""
                )
                cursor = await db.execute("DELETE FROM history_records")
            await db.commit()
            return cursor.rowcount

    async def restore_snapshot(self, records: list[dict], files: list[dict], jobs: list[dict], deleted_rows: dict | None = None) -> None:
        """Restore complete context atomically, preserving any newer conflicting data."""
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                for table, rows in (("scrape_jobs", jobs), ("history_records", records), ("scraped_files", files)):
                    for row in rows:
                        cursor = await db.execute(f"SELECT * FROM {table} WHERE id = ?", (row["id"],))
                        current = await cursor.fetchone()
                        if deleted_rows and (current is None or dict(current) != deleted_rows.get(f"{table}:{row['id']}")):
                            raise ValueError("记录已被新的操作修改，无法安全撤销")
                        if current is not None:
                            if dict(current) == row:
                                continue
                            if not deleted_rows and (table != "history_records" or current["status"] != "deleted" or current["scrape_job_id"] != row.get("scrape_job_id")):
                                raise ValueError("记录已被新的操作修改，无法安全撤销")
                            assignments = ",".join(f"{column} = ?" for column in row if column != "id")
                            await db.execute(f"UPDATE {table} SET {assignments} WHERE id = ?",
                                             tuple(value for column, value in row.items() if column != "id") + (row["id"],))
                        else:
                            await db.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
                await db.commit()
            except aiosqlite.IntegrityError as exc:
                await db.rollback()
                raise ValueError("文件或任务已被新的记录占用，无法安全撤销") from exc
            except BaseException:
                await db.rollback()
                raise

    async def update_scrape_logs_json(self, record_id: str, scrape_logs_json: str) -> None:
        await self._execute(
            "UPDATE history_records SET scrape_logs = ? WHERE id = ?",
            (scrape_logs_json, record_id),
        )

    async def update_on_success(
        self,
        record_id: str,
        folder_path: str,
        duration_seconds: float,
        title: str | None,
        original_title: str | None,
        plot: str | None,
        poster_url: str | None,
        release_date: str | None,
        rating: float | None,
        tags_json: str | None,
        season_number: int | None,
        episode_number: int | None,
        episode_title: str | None,
        episode_overview: str | None,
        episode_still_url: str | None,
        episode_air_date: str | None,
    ) -> None:
        now_iso = datetime.now().isoformat()
        async with self._connect() as db:
            await db.execute(
                """UPDATE history_records SET
                   status = ?, folder_path = ?, duration_seconds = ?,
                   success_count = 1, failed_count = 0,
                   error_message = NULL, conflict_type = NULL, conflict_data = NULL,
                   title = ?, original_title = ?, plot = ?, poster_url = ?,
                   release_date = ?, rating = ?, tags = ?,
                   season_number = ?, episode_number = ?, episode_title = ?,
                   episode_overview = ?, episode_still_url = ?, episode_air_date = ?
                   WHERE id = ?""",
                (TaskStatus.SUCCESS.value, folder_path, duration_seconds,
                 title, original_title, plot, poster_url,
                 release_date, rating, tags_json,
                 season_number, episode_number, episode_title,
                 episode_overview, episode_still_url, episode_air_date, record_id),
            )
            await db.execute(
                """UPDATE scrape_jobs
                   SET status = ?, error_message = NULL,
                       finished_at = COALESCE(finished_at, ?)
                   WHERE history_record_id = ?
                     AND status != 'replaced'
                     AND (id = (SELECT scrape_job_id FROM history_records WHERE id = ?)
                          OR (SELECT scrape_job_id FROM history_records WHERE id = ?) IS NULL)""",
                (TaskStatus.SUCCESS.value, now_iso, record_id, record_id, record_id),
            )
            await db.commit()
