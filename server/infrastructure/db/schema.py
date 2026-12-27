"""Database schema definitions - all table creation statements."""

import aiosqlite

from server.infrastructure.manual_outcomes import ensure_manual_outcomes_schema


MANUAL_JOB_COLUMNS = (
    ("schedule_key", "TEXT"),
    ("metadata_dir", "TEXT DEFAULT ''"),
    ("source", "TEXT DEFAULT 'manual'"),
    ("advanced_settings", "TEXT"),
    ("scan_locator", "TEXT"),
    ("target_locator", "TEXT"),
    ("metadata_locator", "TEXT"),
    ("allow_local_output", "INTEGER DEFAULT 0"),
    ("dispatched_count", "INTEGER"),
    ("config_reuse_key", "TEXT"),
    ("selected_files", "TEXT"),
)

SCRAPE_JOB_COLUMNS = (
    ("operation", "TEXT NOT NULL DEFAULT 'scrape'"),
    ("link_mode", "TEXT"),
    ("advanced_settings", "TEXT"),
    ("file_locator", "TEXT"),
    ("output_locator", "TEXT"),
    ("metadata_locator", "TEXT"),
    ("allow_local_output", "INTEGER DEFAULT 0"),
    ("replaces_job_id", "TEXT"),
    ("replaced_by_job_id", "TEXT"),
    ("correction_history_id", "TEXT"),
    ("correction_tmdb_id", "INTEGER"),
    ("correction_season", "INTEGER"),
    ("correction_episode", "INTEGER"),
    ("continuation_history_id", "TEXT"),
    ("file_action", "TEXT"),
    ("selection_log", "TEXT"),
    ("skip_emby_check", "INTEGER DEFAULT 0"),
    ("output_committed_at", "TEXT"),
    ("cleanup_completed_at", "TEXT"),
    ("cleanup_error", "TEXT"),
)

HISTORY_COLUMNS = (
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
    ("season_number", "INTEGER"),
    ("episode_number", "INTEGER"),
    ("episode_title", "TEXT"),
    ("episode_overview", "TEXT"),
    ("episode_still_url", "TEXT"),
    ("episode_air_date", "TEXT"),
    ("source", "TEXT DEFAULT 'manual'"),
    ("scrape_job_id", "TEXT"),
    ("file_fingerprint", "TEXT"),
)

SCHEDULED_TASK_COLUMNS = (
    ("running_for", "TEXT"),
    ("last_attempt", "TEXT"),
    ("last_status", "TEXT"),
    ("last_error", "TEXT"),
    ("retry_count", "INTEGER DEFAULT 0"),
)


async def _add_missing_columns(
    db: aiosqlite.Connection,
    table: str,
    expected: tuple[tuple[str, str], ...],
) -> None:
    """Add known schema columns without using exceptions as control flow."""
    async with db.execute(f"PRAGMA table_info({table})") as cursor:
        columns = {row[1] for row in await cursor.fetchall()}
    if not columns:
        raise aiosqlite.OperationalError(f"Missing {table} table")
    for name, column_type in expected:
        if name not in columns:
            await db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {column_type}")


async def migrate_manual_jobs_table(db: aiosqlite.Connection) -> None:
    """Migrate manual job columns inside the caller-owned transaction."""
    await _add_missing_columns(db, "manual_jobs", MANUAL_JOB_COLUMNS)


async def migrate_scrape_jobs_table(db: aiosqlite.Connection) -> None:
    """Migrate scrape job columns inside the caller-owned transaction."""
    await _add_missing_columns(db, "scrape_jobs", SCRAPE_JOB_COLUMNS)


async def migrate_history_table(db: aiosqlite.Connection) -> None:
    """Add only missing columns; the caller owns the migration transaction."""
    await _add_missing_columns(db, "history_records", HISTORY_COLUMNS)


async def migrate_scheduled_tasks_table(db: aiosqlite.Connection) -> None:
    """Add scheduler execution-state columns for existing installations."""
    await _add_missing_columns(db, "scheduled_tasks", SCHEDULED_TASK_COLUMNS)


async def create_all_tables(db: aiosqlite.Connection) -> None:
    """Create all database tables."""
    await _create_core_tables(db)
    await _create_auth_tables(db)
    await _create_job_tables(db)
    await ensure_manual_outcomes_schema(db)
    await _create_watcher_tables(db)
    await _create_log_tables(db)
    await _create_media_identity_tables(db)

    # Keep direct schema consumers (including isolated/custom databases) on
    # the same additive compatibility path as the application startup.
    from server.infrastructure.db.compatibility import ensure_compatibility_schema

    await ensure_compatibility_schema(db)


async def _create_core_tables(db: aiosqlite.Connection) -> None:
    """Create core configuration tables."""
    # Config table - application settings
    await db.execute("""
        CREATE TABLE IF NOT EXISTS config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE NOT NULL,
            value TEXT NOT NULL,
            encrypted INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Auth config table - JWT secret and auth settings
    await db.execute("""
        CREATE TABLE IF NOT EXISTS auth_config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE NOT NULL,
            value TEXT NOT NULL,
            encrypted INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)


async def _create_auth_tables(db: aiosqlite.Connection) -> None:
    """Create authentication related tables."""
    # Admin table
    await db.execute("""
        CREATE TABLE IF NOT EXISTS admin (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            avatar TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS admin_singleton_insert
        BEFORE INSERT ON admin
        WHEN EXISTS (SELECT 1 FROM admin)
        BEGIN
            SELECT RAISE(ABORT, 'only one administrator is allowed');
        END
    """)

    # 迁移: 为旧数据库添加 avatar 字段
    cursor = await db.execute("PRAGMA table_info(admin)")
    columns = {row[1] for row in await cursor.fetchall()}
    if "avatar" not in columns:
        await db.execute("ALTER TABLE admin ADD COLUMN avatar TEXT")

    # Sessions table
    await db.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            refresh_token_hash TEXT NOT NULL,
            device_name TEXT,
            device_type TEXT DEFAULT 'desktop',
            ip_address TEXT,
            user_agent TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP NOT NULL,
            last_used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Login history table
    await db.execute("""
        CREATE TABLE IF NOT EXISTS login_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL,
            ip_address TEXT,
            user_agent TEXT,
            device_name TEXT,
            login_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            success INTEGER NOT NULL DEFAULT 0,
            failure_reason TEXT,
            session_id TEXT
        )
    """)

    # Login attempts table
    await db.execute("""
        CREATE TABLE IF NOT EXISTS login_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            client_ip TEXT NOT NULL,
            attempts INTEGER DEFAULT 0,
            last_attempt TIMESTAMP,
            UNIQUE(client_ip)
        )
    """)

    # 账户级失败计数与 IP 级计数分开保存：旧版 login_attempts 数据继续
    # 作为 IP 计数使用，新增表只承担用户名维度的限制，避免迁移时改写旧记录。
    await db.execute("""
        CREATE TABLE IF NOT EXISTS login_account_attempts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            attempts INTEGER DEFAULT 0,
            last_attempt TIMESTAMP
        )
    """)

    # Refresh token rotation history. 只保存哈希，不保存令牌明文；旧令牌
    # 被再次提交时可识别为重放并撤销对应会话。
    await db.execute("""
        CREATE TABLE IF NOT EXISTS refresh_token_history (
            token_hash TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_refresh_token_history_session "
        "ON refresh_token_history(session_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_refresh_token_hash "
        "ON sessions(refresh_token_hash)"
    )


async def _create_job_tables(db: aiosqlite.Connection) -> None:
    """Create job and task related tables."""
    # Manual jobs table
    await db.execute("""
        CREATE TABLE IF NOT EXISTS manual_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scan_path TEXT NOT NULL,
            target_folder TEXT NOT NULL,
            metadata_dir TEXT DEFAULT '',
            link_mode INTEGER NOT NULL DEFAULT 2,
            delete_empty_parent INTEGER DEFAULT 1,
            config_reuse_id INTEGER,
            source TEXT DEFAULT 'manual',
            advanced_settings TEXT,
            scan_locator TEXT,
            target_locator TEXT,
            metadata_locator TEXT,
            allow_local_output INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            success_count INTEGER DEFAULT 0,
            skip_count INTEGER DEFAULT 0,
            error_count INTEGER DEFAULT 0,
            total_count INTEGER DEFAULT 0,
            error_message TEXT
        )
    """)
    await migrate_manual_jobs_table(db)
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_manual_jobs_schedule_key "
        "ON manual_jobs(schedule_key)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_manual_jobs_status_created "
        "ON manual_jobs(status, created_at)"
    )

    # Scheduled tasks table
    await db.execute("""
        CREATE TABLE IF NOT EXISTS scheduled_tasks (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            folder_path TEXT NOT NULL,
            cron_expression TEXT NOT NULL,
            enabled INTEGER DEFAULT 1,
            last_run TEXT,
            last_attempt TEXT,
            last_status TEXT,
            last_error TEXT,
            retry_count INTEGER DEFAULT 0,
            next_run TEXT,
            created_at TEXT NOT NULL
        )
    """)
    await migrate_scheduled_tasks_table(db)

    # History records table
    await db.execute("""
        CREATE TABLE IF NOT EXISTS history_records (
            id TEXT PRIMARY KEY,
            task_name TEXT NOT NULL,
            folder_path TEXT NOT NULL,
            executed_at TEXT NOT NULL,
            status TEXT NOT NULL,
            total_files INTEGER NOT NULL,
            success_count INTEGER NOT NULL,
            failed_count INTEGER NOT NULL,
            duration_seconds REAL NOT NULL,
            error_message TEXT,
            manual_job_id INTEGER,
            title TEXT,
            original_title TEXT,
            plot TEXT,
            tags TEXT,
            cover_url TEXT,
            poster_url TEXT,
            thumb_url TEXT,
            release_date TEXT,
            rating REAL,
            scrape_logs TEXT
        )
    """)
    await migrate_history_table(db)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_history_executed_at "
        "ON history_records(executed_at DESC)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_history_status_executed "
        "ON history_records(status, executed_at DESC)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_history_manual_executed "
        "ON history_records(manual_job_id, executed_at DESC)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_history_scrape_job "
        "ON history_records(scrape_job_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_history_fingerprint_status "
        "ON history_records(file_fingerprint, status)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_history_folder_status "
        "ON history_records(folder_path, status)"
    )

    # Scrape jobs table
    await db.execute("""
        CREATE TABLE IF NOT EXISTS scrape_jobs (
            id TEXT PRIMARY KEY,
            file_path TEXT NOT NULL,
            output_dir TEXT NOT NULL,
            metadata_dir TEXT,
            link_mode TEXT,
            source TEXT NOT NULL DEFAULT 'manual',
            source_id INTEGER,
            advanced_settings TEXT,
            file_locator TEXT,
            output_locator TEXT,
            metadata_locator TEXT,
            allow_local_output INTEGER DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT,
            error_message TEXT,
            history_record_id TEXT,
            replaces_job_id TEXT,
            replaced_by_job_id TEXT,
            correction_history_id TEXT,
            correction_tmdb_id INTEGER,
            correction_season INTEGER,
            correction_episode INTEGER,
            continuation_history_id TEXT,
            file_action TEXT,
            selection_log TEXT,
            skip_emby_check INTEGER DEFAULT 0,
            output_committed_at TEXT,
            cleanup_completed_at TEXT,
            cleanup_error TEXT
        )
    """)
    await migrate_scrape_jobs_table(db)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_scrape_jobs_status_created "
        "ON scrape_jobs(status, created_at)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_scrape_jobs_source_status "
        "ON scrape_jobs(source, source_id, status)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_scrape_jobs_history_record "
        "ON scrape_jobs(history_record_id)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_scrape_jobs_file_status "
        "ON scrape_jobs(file_path, status)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_scrape_jobs_continuation_history "
        "ON scrape_jobs(continuation_history_id)"
    )

    # Scraped files table
    await db.execute("""
        CREATE TABLE IF NOT EXISTS scraped_files (
            id TEXT PRIMARY KEY,
            source_path TEXT NOT NULL UNIQUE,
            target_path TEXT,
            file_size INTEGER NOT NULL,
            tmdb_id INTEGER,
            season INTEGER,
            episode INTEGER,
            title TEXT,
            scraped_at TEXT NOT NULL,
            history_record_id TEXT
        )
    """)
    await db.execute("DROP INDEX IF EXISTS idx_scraped_files_source")
    await _add_missing_columns(db, "scraped_files", (("target_signature", "TEXT"), ("source_signature", "TEXT")))
    await db.execute("CREATE INDEX IF NOT EXISTS idx_scraped_files_target ON scraped_files(target_path)")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_scraped_files_history_record "
        "ON scraped_files(history_record_id)"
    )


async def _create_watcher_tables(db: aiosqlite.Connection) -> None:
    """Create file watcher related tables."""
    # Watched folders table
    await db.execute("""
        CREATE TABLE IF NOT EXISTS watched_folders (
            id TEXT PRIMARY KEY,
            path TEXT NOT NULL UNIQUE,
            enabled INTEGER DEFAULT 1,
            mode TEXT DEFAULT 'realtime',
            scan_interval_seconds INTEGER DEFAULT 60,
            file_stable_seconds INTEGER DEFAULT 30,
            auto_scrape INTEGER DEFAULT 1,
            output_dir TEXT,
            provider TEXT DEFAULT 'local',
            file_id TEXT,
            last_scan TEXT,
            created_at TEXT NOT NULL
        )
    """)


async def _create_log_tables(db: aiosqlite.Connection) -> None:
    """Create logging related tables."""
    # Logs table - application logs storage
    await db.execute("""
        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            level TEXT NOT NULL,
            logger TEXT NOT NULL,
            message TEXT NOT NULL,
            extra_data TEXT,
            request_id TEXT,
            user_id INTEGER
        )
    """)

    # Create indexes for efficient querying
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_logs_timestamp ON logs(timestamp)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_logs_level ON logs(level)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_logs_logger ON logs(logger)"
    )

    # Log config table - singleton configuration
    await db.execute("""
        CREATE TABLE IF NOT EXISTS log_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            log_level TEXT DEFAULT 'INFO',
            console_enabled INTEGER DEFAULT 1,
            file_enabled INTEGER DEFAULT 1,
            db_enabled INTEGER DEFAULT 1,
            max_file_size_mb INTEGER DEFAULT 10,
            max_file_count INTEGER DEFAULT 5,
            db_retention_days INTEGER DEFAULT 30,
            realtime_enabled INTEGER DEFAULT 1
        )
    """)

    # Insert default config if not exists
    await db.execute("""
        INSERT OR IGNORE INTO log_config (id) VALUES (1)
    """)


async def _create_media_identity_tables(db: aiosqlite.Connection) -> None:
    """Create AI recognition and media version tables."""
    await db.execute("""
        CREATE TABLE IF NOT EXISTS media_identities (
            identity_key TEXT PRIMARY KEY,
            tmdb_id INTEGER NOT NULL,
            season INTEGER NOT NULL,
            episode INTEGER NOT NULL,
            title TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS media_versions (
            source_fingerprint TEXT PRIMARY KEY,
            identity_key TEXT NOT NULL,
            source_path TEXT NOT NULL,
            target_path TEXT,
            quality_score INTEGER NOT NULL DEFAULT 0,
            quality_labels TEXT,
            target_signature TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(identity_key) REFERENCES media_identities(identity_key)
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_media_versions_identity ON media_versions(identity_key)"
    )
    await db.execute("""
        CREATE TABLE IF NOT EXISTS media_aliases (
            alias_type TEXT NOT NULL,
            normalized_alias TEXT NOT NULL,
            display_alias TEXT NOT NULL,
            tmdb_id INTEGER NOT NULL,
            season INTEGER,
            episode INTEGER,
            source TEXT NOT NULL DEFAULT 'manual',
            confirmed INTEGER NOT NULL DEFAULT 0,
            use_count INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(alias_type, normalized_alias)
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_media_aliases_tmdb ON media_aliases(tmdb_id)"
    )

