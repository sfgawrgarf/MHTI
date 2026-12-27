"""Scheduler service for managing scheduled tasks."""

import uuid
import asyncio
import logging
from datetime import datetime
from pathlib import Path

from croniter import croniter

from server.common.path_security import PathSecurityError, validate_media_path
from server.infrastructure.db import DATABASE_PATH
from server.infrastructure.repositories.scheduler_repository import SchedulerRepository
from server.models.scheduler import (
    ScheduledTask,
    ScheduledTaskCreate,
    ScheduledTaskUpdate,
)
from server.models.storage import is_p115_virtual_path

logger = logging.getLogger(__name__)
SCHEDULER_POLL_INTERVAL_SECONDS = 5.0


class SchedulerService:
    """Service for managing scheduled scraping tasks."""

    def __init__(self, db_path: Path | None = None):
        """Initialize scheduler service."""
        self.db_path = db_path or DATABASE_PATH
        self._repo = SchedulerRepository(db_path)
        self._task: asyncio.Task | None = None
        self._wake_event = asyncio.Event()
        self._pending_finishes: dict[str, tuple[dict, datetime, str | None]] = {}

    def _wake(self) -> None:
        self._wake_event.set()

    @staticmethod
    def _validate_folder_path(folder_path: str) -> str:
        raw = (folder_path or "").strip()
        if not raw:
            raise PathSecurityError("目录路径不能为空")
        if is_p115_virtual_path(raw):
            return raw.rstrip("/") or "/115网盘"
        normalized = validate_media_path(raw)
        if normalized.exists() and not normalized.is_dir():
            raise PathSecurityError(f"定时任务路径不是目录: {normalized}")
        return str(normalized)

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        await self._repo.recover_running(datetime.now())
        self._wake_event.clear()
        self._task = asyncio.create_task(self._run(), name="mhti-scheduler")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        last_backup_cleanup = None
        cleanup_interval = 3600
        while True:
            self._wake_event.clear()
            try:
                if last_backup_cleanup is None or (datetime.now() - last_backup_cleanup).total_seconds() >= cleanup_interval:
                    from server.application.correction_service import cleanup_expired_correction_backups
                    last_backup_cleanup = datetime.now()
                    try:
                        await cleanup_expired_correction_backups()
                        cleanup_interval = 3600
                    except Exception:
                        cleanup_interval = 60
                        logger.exception("纠正备份清理失败，60 秒后重试")
                await self.tick_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("定时调度失败，将在下一轮重试")
            await self._wait_for_next_poll()

    async def _wait_for_next_poll(self) -> None:
        sleep_task = asyncio.create_task(asyncio.sleep(SCHEDULER_POLL_INTERVAL_SECONDS))
        wake_task = asyncio.create_task(self._wake_event.wait())
        done, pending = await asyncio.wait(
            {sleep_task, wake_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            task.result()

    async def tick_once(self, now: datetime | None = None) -> None:
        now = now or datetime.now()
        # Retry completion writes without dispatching the same occurrence again.
        for task_id, completion in list(self._pending_finishes.items()):
            await self._repo.finish_run(*completion)
            self._pending_finishes.pop(task_id, None)
        for _ in range(20):
            claimed = await self._repo.claim_due(now)
            if claimed is None:
                return
            error = None
            try:
                await self._dispatch(claimed)
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                logger.exception("定时任务投递失败: %s", claimed["id"])
            self._pending_finishes[claimed["id"]] = (claimed, now, error)
            await self._repo.finish_run(claimed, now, error)
            self._pending_finishes.pop(claimed["id"], None)

    async def _dispatch(self, claimed: dict) -> None:
        from server.application.manual_job_service import ManualJobService
        from server.domain.system.config_service import ConfigService
        from server.models.manual_job import ManualJobCreate, LinkMode
        from server.models.storage import StorageLocator, StorageProvider

        config_service = ConfigService(db_path=self.db_path)
        config = await config_service.get_organize_config()
        if not config.organize_dir:
            raise ValueError("定时任务执行前请先设置整理输出目录")
        path = self._validate_folder_path(claimed["folder_path"])
        scan_locator = None
        is_cloud = is_p115_virtual_path(path)
        if is_cloud:
            from server.domain.integration.p115_service import P115Service
            file_id = await P115Service(config_service).resolve_directory_id_by_path(path)
            scan_locator = StorageLocator(provider=StorageProvider.P115, path=path, file_id=file_id)
        modes = {"copy": LinkMode.COPY, "move": LinkMode.MOVE, "hardlink": LinkMode.HARDLINK, "symlink": LinkMode.SYMLINK}
        local_download = is_cloud and not is_p115_virtual_path(config.organize_dir)
        requested_mode = modes[config.organize_mode.value]
        if local_download or (is_cloud and requested_mode in (LinkMode.HARDLINK, LinkMode.SYMLINK)):
            effective_mode = LinkMode.COPY
        else:
            effective_mode = requested_mode
        job = ManualJobCreate(
            scan_path=path, target_folder=config.organize_dir,
            scan_locator=scan_locator, metadata_dir=config.metadata_dir,
            link_mode=effective_mode,
            allow_local_output=local_download,
            delete_empty_parent=config.auto_clean_source,
            schedule_key=f"{claimed['id']}:{claimed['running_for']}",
        )
        await ManualJobService(db_path=self.db_path).create_job(job)

    def _calculate_next_run(self, cron_expression: str) -> datetime | None:
        """Calculate next run time from cron expression."""
        try:
            cron = croniter(cron_expression, datetime.now())
            return cron.get_next(datetime)
        except (ValueError, KeyError) as exc:
            raise ValueError("Cron 表达式没有可执行的下一次时间") from exc

    def _validate_cron(self, cron_expression: str) -> bool:
        """Validate cron expression."""
        try:
            croniter(cron_expression)
            return True
        except (ValueError, KeyError):
            return False

    async def create_task(self, task: ScheduledTaskCreate) -> ScheduledTask:
        """Create a new scheduled task."""
        if not self._validate_cron(task.cron_expression):
            raise ValueError("无效的 Cron 表达式")
        safe_folder_path = self._validate_folder_path(task.folder_path)
        task_id = uuid.uuid4().hex
        now = datetime.now()
        next_run = self._calculate_next_run(task.cron_expression) if task.enabled else None

        await self._repo.insert_task(
            task_id=task_id,
            name=task.name,
            folder_path=safe_folder_path,
            cron_expression=task.cron_expression,
            enabled=1 if task.enabled else 0,
            next_run=next_run.isoformat() if next_run else None,
            created_at=now.isoformat(),
        )
        self._wake()

        return ScheduledTask(
            id=task_id,
            name=task.name,
            folder_path=safe_folder_path,
            cron_expression=task.cron_expression,
            enabled=task.enabled,
            next_run=next_run,
            created_at=now,
        )

    async def get_task(self, task_id: str) -> ScheduledTask | None:
        """Get a scheduled task by ID."""
        row = await self._repo.get_task(task_id)
        if row is None:
            return None

        return self._row_to_task(row)

    async def list_tasks(self) -> list[ScheduledTask]:
        """List all scheduled tasks."""
        rows = await self._repo.list_tasks()
        return [self._row_to_task(row) for row in rows]

    async def update_task(self, task_id: str, update: ScheduledTaskUpdate) -> ScheduledTask | None:
        """Update a scheduled task."""
        if update.cron_expression is not None and not self._validate_cron(update.cron_expression):
            raise ValueError("无效的 Cron 表达式")
        safe_folder_path = (
            self._validate_folder_path(update.folder_path)
            if update.folder_path is not None
            else None
        )
        while (task := await self.get_task(task_id)) is not None:
            cron = update.cron_expression if update.cron_expression is not None else task.cron_expression
            enabled = task.enabled if update.enabled is None else update.enabled
            timing_changed = (cron, enabled) != (task.cron_expression, task.enabled)
            next_run = self._calculate_next_run(cron) if timing_changed and enabled else None
            if await self._repo.update_task(
                task_id=task_id, name=update.name, folder_path=safe_folder_path,
                cron_expression=cron, enabled=enabled, update_timing=timing_changed,
                next_run=next_run.isoformat() if next_run else None,
                previous_timing=(task.cron_expression, task.enabled),
            ):
                self._wake()
                return await self.get_task(task_id)
        return None

    async def delete_task(self, task_id: str) -> bool:
        """Delete a scheduled task."""
        deleted = await self._repo.delete_task(task_id)
        if deleted:
            self._wake()
        return deleted

    async def toggle_task(self, task_id: str) -> ScheduledTask | None:
        """Toggle task enabled status."""
        task = await self.get_task(task_id)
        if task is None:
            return None

        return await self.update_task(task_id, ScheduledTaskUpdate(enabled=not task.enabled))

    def _row_to_task(self, row) -> ScheduledTask:
        """Convert database row to ScheduledTask."""
        return ScheduledTask(
            id=row["id"],
            name=row["name"],
            folder_path=row["folder_path"],
            cron_expression=row["cron_expression"],
            enabled=bool(row["enabled"]),
            last_run=datetime.fromisoformat(row["last_run"]) if row["last_run"] else None,
            last_attempt=datetime.fromisoformat(row["last_attempt"]) if row["last_attempt"] else None,
            last_status=row["last_status"],
            last_error=row["last_error"],
            retry_count=int(row["retry_count"] or 0),
            next_run=datetime.fromisoformat(row["next_run"]) if row["next_run"] else None,
            created_at=datetime.fromisoformat(row["created_at"]) if row["created_at"] else None,
        )
