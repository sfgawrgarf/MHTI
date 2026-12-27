"""Folder watcher service for monitoring and auto-scraping."""

import asyncio
import logging
import json
import time
import uuid
from abc import ABC, abstractmethod
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler, FileCreatedEvent, FileMovedEvent

from server.common.path_security import PathSecurityError, validate_media_path
from server.application.file_io import run_file_io
from server.infrastructure.db import DATABASE_PATH
from server.infrastructure.repositories.watcher_repository import WatcherRepository
from server.models.watcher import (
    DetectedFile,
    WatchedFolder,
    WatchedFolderCreate,
    WatchedFolderUpdate,
    WatcherMode,
    WatcherNotification,
    WatcherProvider,
    WatcherStatus,
    WatcherStatusResponse,
)
from server.models.storage import is_p115_virtual_path

logger = logging.getLogger(__name__)

# Video file extensions to watch — 与 file_service.SUPPORTED_VIDEO_EXTENSIONS 保持一致
from server.domain.media.file_service import SUPPORTED_VIDEO_EXTENSIONS as VIDEO_EXTENSIONS


def _local_scan_snapshot(path: str) -> list[tuple[str, int, float, int, int]]:
    """Bounded scanning/stat work, executed outside the event-loop thread."""
    from server.domain.media.file_service import FileService

    snapshot = []
    for item in FileService().scan_folder(path):
        try:
            st = Path(item.path).stat()
        except FileNotFoundError:
            continue
        snapshot.append((item.path, st.st_size, st.st_mtime, st.st_ino, st.st_mtime_ns))
    return snapshot


@dataclass
class PendingFile:
    """A detected file waiting for a durable scrape-job handoff."""

    path: str
    detected_at: float
    folder: WatchedFolder
    file_id: str | None = None
    parent_id: str | None = None
    file_size: int = 0


class VideoFileHandler(FileSystemEventHandler):
    """处理视频文件事件的处理器"""

    def __init__(
        self,
        folder: WatchedFolder,
        callback: Callable[[str, WatchedFolder], None],
        loop: asyncio.AbstractEventLoop | None = None,
    ):
        self.folder = folder
        self.callback = callback
        self._loop = loop

    def _is_video_file(self, path: str) -> bool:
        """检查是否为视频文件"""
        ext = Path(path).suffix.lower()
        from server.domain.media.file_service import is_internal_video_path
        return ext in VIDEO_EXTENSIONS and not is_internal_video_path(Path(path))

    def _dispatch(self, path: str) -> None:
        """Marshal watchdog thread callbacks onto the service event loop."""
        if self._loop is not None and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(self.callback, path, self.folder)
                return
            except RuntimeError:
                pass
        self.callback(path, self.folder)

    def on_created(self, event: FileCreatedEvent) -> None:
        """文件创建事件"""
        if event.is_directory:
            return
        if self._is_video_file(event.src_path):
            logger.info(f"检测到新文件: {event.src_path}")
            self._dispatch(event.src_path)

    def on_moved(self, event: FileMovedEvent) -> None:
        """文件移动事件（重命名）"""
        if event.is_directory:
            return
        if self._is_video_file(event.dest_path):
            logger.info(f"检测到移动文件: {event.dest_path}")
            self._dispatch(event.dest_path)


class WatchStrategy(ABC):
    """监控策略抽象基类"""

    def __init__(self, folder: WatchedFolder, on_file_detected: Callable[[str, WatchedFolder], None]):
        self.folder = folder
        self.on_file_detected = on_file_detected
        self._running = False

    @property
    def running(self) -> bool:
        """Whether the strategy has successfully acquired its runtime resource."""
        return self._running

    @abstractmethod
    async def start(self) -> None:
        pass

    @abstractmethod
    async def stop(self) -> None:
        pass


class RealtimeStrategy(WatchStrategy):
    """实时监控策略 - 使用 watchdog"""

    def __init__(
        self,
        folder: WatchedFolder,
        on_file_detected: Callable[[str, WatchedFolder], None],
        *,
        loop: asyncio.AbstractEventLoop | None = None,
    ):
        super().__init__(folder, on_file_detected)
        self._observer: Observer | None = None
        self._loop = loop

    async def start(self) -> None:
        if self._running or not await run_file_io(Path(self.folder.path).exists):
            return
        loop = self._loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        self._observer = Observer()
        handler = VideoFileHandler(self.folder, self.on_file_detected, loop=loop)
        self._observer.schedule(handler, self.folder.path, recursive=True)
        self._observer.start()
        self._running = True
        logger.info(f"[实时模式] 开始监控: {self.folder.path}")

    async def stop(self) -> None:
        observer = self._observer
        self._observer = None
        if observer:
            observer.stop()
            await run_file_io(observer.join, 5)
            if observer.is_alive():
                self._observer = observer
                raise RuntimeError(f"实时监控线程未在超时内停止: {self.folder.path}")
        self._running = False


class CompatStrategy(WatchStrategy):
    """兼容模式策略 - 定时轮询扫描"""

    def __init__(self, folder: WatchedFolder, on_file_detected: Callable[[str, WatchedFolder], None]):
        super().__init__(folder, on_file_detected)
        self._scan_task: asyncio.Task | None = None
        self._known_files: dict[str, tuple] = {}

    async def start(self) -> None:
        if self._running or not await run_file_io(Path(self.folder.path).exists):
            return
        self._running = True
        await self._init_known_files()
        self._scan_task = asyncio.create_task(self._scan_loop())
        logger.info(f"[兼容模式] 开始监控: {self.folder.path}")

    async def stop(self) -> None:
        self._running = False
        task = self._scan_task
        self._scan_task = None
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._known_files.clear()

    async def _init_known_files(self) -> None:
        self._known_files = {
            path: tuple(identity) for path, *identity in await run_file_io(_local_scan_snapshot, self.folder.path)
        }

    async def _scan_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(self.folder.scan_interval_seconds)
                if not self._running:
                    break
                current = {
                    path: tuple(identity) for path, *identity in await run_file_io(_local_scan_snapshot, self.folder.path)
                }
                for fp, identity in current.items():
                    if self._known_files.get(fp) != identity:
                        self.on_file_detected(fp, self.folder)
                self._known_files = current
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[兼容模式] 扫描出错: {e}")


class P115ScanStrategy(WatchStrategy):
    """115 网盘监控策略 - 定时轮询 115 目录对比 file_id 找新增文件。

    115 文件已稳定（不像本地文件可能在写入中），检测到新文件后直接加入
    _pending_files（复用稳定等待逻辑统一处理）。
    """

    def __init__(self, folder: WatchedFolder, on_file_detected: Callable[[str, WatchedFolder], None]):
        super().__init__(folder, on_file_detected)
        self._scan_task: asyncio.Task | None = None
        self._needs_baseline = False
        self._known_file_ids: set[str] = set()
        self._p115_service: Any = None
        # 新检测文件的元数据（file_id/parent_id），供 _create_jobs_for_files 使用
        self.detected_meta: dict[str, dict] = {}

    async def _get_p115_service(self):
        """懒加载 P115Service（避免 import 循环 + 启动时未登录报错）。"""
        if self._p115_service is None:
            from server.domain.integration.p115_service import P115Service
            from server.domain.system.config_service import ConfigService
            self._p115_service = P115Service(ConfigService())
        return self._p115_service

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        # 初始化已知文件集合（首次扫描不触发新增）
        try:
            await self._init_known_files()
        except Exception as e:
            self._needs_baseline = True
            logger.warning(f"[115监控] 初始扫描失败（可能未登录）: {e}")
        self._scan_task = asyncio.create_task(self._scan_loop())
        logger.info(f"[115监控] 开始监控: {self.folder.path}")

    async def stop(self) -> None:
        self._running = False
        task = self._scan_task
        self._scan_task = None
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._known_file_ids.clear()
        self.detected_meta.clear()

    async def _init_known_files(self) -> None:
        """首次扫描记录已有文件，不触发回调。"""
        svc = await self._get_p115_service()
        entries = await svc.scan_folder(
            path=self.folder.path,
            file_id=self.folder.file_id,
        )
        for entry in entries:
            fid = entry.get("file_id")
            if fid:
                self._known_file_ids.add(str(fid))

    async def _scan_loop(self) -> None:
        """定时轮询 115 目录，对比 file_id 找新增视频文件。"""
        while self._running:
            try:
                await asyncio.sleep(self.folder.scan_interval_seconds)
                if not self._running:
                    break
                if self._needs_baseline:
                    await self._init_known_files()
                    self._needs_baseline = False
                    continue
                svc = await self._get_p115_service()
                entries = await svc.scan_folder(
                    path=self.folder.path,
                    file_id=self.folder.file_id,
                )
                current_ids: set[str] = set()
                for entry in entries:
                    fid = entry.get("file_id")
                    if not fid:
                        continue
                    fid_str = str(fid)
                    current_ids.add(fid_str)
                    if fid_str not in self._known_file_ids:
                        # 新文件：存元数据并触发回调（加入待处理队列）
                        file_path = entry.get("path", "")
                        if file_path:
                            self.detected_meta[file_path] = {
                                "file_id": fid_str,
                                "parent_id": entry.get("parent_id"),
                                "size": entry.get("size"),
                            }
                            self.on_file_detected(file_path, self.folder)
                        logger.info(f"[115监控] 检测到新文件: {file_path or fid_str}")
                self._known_file_ids = current_ids
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[115监控] 扫描出错: {e}")


class P115EventStrategy(WatchStrategy):
    """115 网盘事件监控策略 - 定时拉取生活事件 API 找新增视频文件。

    相比 P115ScanStrategy 的全量目录扫描，事件模式只处理增量事件，
    响应更快、开销更低。依赖 115 生活事件 API（life_list）。
    """

    # 表示文件新增类的行为类型（与 115 life_list 实际返回值对齐）
    NEW_FILE_BEHAVIORS = {
        "upload_file", "copy_file", "move_file",
        "receive", "recv", "receive_file", "receive_files",
        "offline_download",
    }

    MAX_PROCESSED_FILE_IDS = 10_000

    def __init__(self, folder: WatchedFolder, on_file_detected: Callable[[str, WatchedFolder], None]):
        super().__init__(folder, on_file_detected)
        self._scan_task: asyncio.Task | None = None
        self._needs_baseline = False
        self._last_update_time: int = 0  # 已处理的最大 update_time（去重）
        self._boundary_events: set[str] = set()
        self._client: Any = None
        self._credentials: tuple[str, str] | None = None
        self.detected_meta: dict[str, dict] = {}
        # 监控目录及其所有子目录的 id 集合（用于 parent_id 匹配）
        self._watched_dir_ids: set[str] = set()
        self._directory_paths: dict[str, str] = {}
        # 已处理过的 file_id 有界集合（防止刮削产生的整理事件导致循环且限制内存）
        self._processed_file_ids: OrderedDict[str, None] = OrderedDict()

    def _remember_processed_file_id(self, file_id: str) -> None:
        self._processed_file_ids[file_id] = None
        self._processed_file_ids.move_to_end(file_id)
        while len(self._processed_file_ids) > self.MAX_PROCESSED_FILE_IDS:
            self._processed_file_ids.popitem(last=False)

    async def _get_client(self):
        """懒加载 115 client。"""
        from server.domain.integration.p115_service import P115Service
        from server.domain.system.config_service import ConfigService
        svc = P115Service(ConfigService())
        config = await svc.config_service.get_115_config()
        credentials = (config.cookies, config.app)
        if not config.is_logged_in:
            self._client = None
            self._needs_baseline = True
            raise ValueError("115 未登录")
        if self._client is None or credentials != self._credentials:
            if self._client is not None:
                self._needs_baseline = True
            self._client = await svc._load_p115_client_with_config(config)
            self._credentials = credentials
            self._last_update_time = 0
            self._boundary_events.clear()
            self._processed_file_ids.clear()
            self.detected_meta.clear()
        return self._client

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        # 首次初始化：收集监控目录的子目录 id + 记录当前最大事件时间
        try:
            await self._init()
        except Exception as e:
            self._needs_baseline = True
            logger.warning(f"[115事件] 初始化失败（可能未登录）: {e}")
        self._scan_task = asyncio.create_task(self._event_loop())
        logger.info(f"[115事件] 开始监控: {self.folder.path}")

    async def stop(self) -> None:
        self._running = False
        task = self._scan_task
        self._scan_task = None
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._processed_file_ids.clear()
        self._watched_dir_ids.clear()
        self._directory_paths.clear()
        self._boundary_events.clear()
        self.detected_meta.clear()

    async def _init(self) -> None:
        """首次初始化：收集子目录 id + 记录当前最大事件时间（不触发回调）。"""
        # 收集监控目录及其所有子目录的 id（用于 parent_id 匹配）
        await self._collect_dir_ids()

        # 记录当前最大事件时间
        client = await self._get_client()
        events = await self._read_event_pages(client, baseline=True)
        if events:
            self._last_update_time = max(e["update_time"] for e in events)
            self._boundary_events = {self._event_key(e) for e in events if e.get("update_time", 0) == self._last_update_time}

    async def _collect_dir_ids(self) -> None:
        """递归收集监控目录及其所有子目录的 id。"""
        from server.domain.integration.p115_service import P115Service
        from server.domain.system.config_service import ConfigService

        svc = P115Service(ConfigService())
        paths = {}
        root_id = self.folder.file_id or await svc.resolve_directory_id_by_path(self.folder.path)
        paths[str(root_id)] = self.folder.path
        await self._collect_subdir_ids(svc, self.folder.path, str(root_id), paths=paths)
        self._directory_paths = paths
        self._watched_dir_ids = set(paths)

    async def _collect_subdir_ids(
        self, svc: Any, path: str, file_id: str | None, depth: int = 0, *, paths: dict | None = None
    ) -> None:
        """收集任意深度的子目录，并完整遍历每个目录的分页。"""
        queue: list[tuple[str, str | None]] = [(path, file_id)]
        visited: set[str] = set()
        page_size = 100

        while queue:
            current_path, current_id = queue.pop(0)
            visit_key = str(current_id or current_path)
            if visit_key in visited:
                continue
            visited.add(visit_key)

            page = 1
            while True:
                try:
                    result = await svc.browse(
                        path=current_path,
                        file_id=current_id,
                        page=page,
                        page_size=page_size,
                    )
                except Exception as exc:
                    logger.warning(
                        "[115事件] 收集子目录失败 path=%s page=%s: %s",
                        current_path,
                        page,
                        exc,
                    )
                    raise

                entries = result.get("entries", [])
                for entry in entries:
                    if entry.get("is_dir") and entry.get("file_id"):
                        child_id = str(entry["file_id"])
                        child_path = entry.get("path") or f"{current_path}/{entry.get('name', '')}"
                        if paths is None:
                            self._directory_paths[child_id] = child_path
                            self._watched_dir_ids.add(child_id)
                        else:
                            paths[child_id] = child_path
                        queue.append((child_path, child_id))

                total = result.get("total")
                if len(entries) < page_size or (
                    isinstance(total, int) and total <= page * page_size
                ):
                    break
                page += 1

    def _extract_events(self, resp: Any) -> list[dict]:
        """从 life_list 响应提取事件列表。"""
        if not isinstance(resp, dict) or not resp.get("state"):
            return []
        data = resp.get("data") or {}
        return data.get("list") or []

    @staticmethod
    def _event_key(event: dict) -> str:
        return json.dumps(event, sort_keys=True, ensure_ascii=False, default=str)

    async def _read_event_pages(self, client, *, baseline=False) -> list[dict]:
        events = []
        payload = 0
        cursors = set()
        boundary = self._last_update_time
        while True:
            response = await client.life_list(payload, async_=True)
            if not isinstance(response, dict) or not response.get("state"):
                raise ValueError("115 生活事件读取失败")
            page = self._extract_events(response)
            if baseline and not events and page:
                boundary = max(item.get("update_time", 0) for item in page)
            events.extend(page)
            cursor = (response.get("data") or {}).get("last_data")
            if not page or not cursor or min(item.get("update_time", 0) for item in page) < boundary:
                return events
            token = cursor if isinstance(cursor, str) else json.dumps(cursor, sort_keys=True)
            if token in cursors:
                raise ValueError("115 生活事件分页游标未推进")
            cursors.add(token)
            payload = {"last_data": token}

    async def _event_loop(self) -> None:
        """定时拉取生活事件，找新增视频文件。"""
        while self._running:
            try:
                await asyncio.sleep(self.folder.scan_interval_seconds)
                if not self._running:
                    break
                client = await self._get_client()
                if self._needs_baseline:
                    await self._init()
                    self._needs_baseline = False
                    continue
                events = await self._read_event_pages(client)
                if not events:
                    continue

                if any(
                    str(item.get("parent_id", "")) not in getattr(self, "_directory_paths", {})
                    for event in events if event.get("behavior_type") in self.NEW_FILE_BEHAVIORS
                    and (event.get("update_time", 0) > self._last_update_time
                         or event.get("update_time", 0) == self._last_update_time and self._event_key(event) not in self._boundary_events)
                    for item in event.get("items", [])
                ):
                    await self._collect_dir_ids()

                new_max_time = self._last_update_time
                boundary_events = set(self._boundary_events)
                for event in events:
                    evt_time = event.get("update_time", 0)
                    event_key = self._event_key(event)
                    if evt_time < self._last_update_time or (evt_time == self._last_update_time and event_key in self._boundary_events):
                        continue  # 已处理
                    if evt_time > new_max_time:
                        new_max_time = evt_time
                        boundary_events = set()
                    if evt_time == new_max_time:
                        boundary_events.add(event_key)

                    behavior = event.get("behavior_type", "")
                    if behavior not in self.NEW_FILE_BEHAVIORS:
                        continue

                    for item in event.get("items", []):
                        self._process_event_item(item)

                self._last_update_time = new_max_time
                self._boundary_events = boundary_events

                # 定期刷新子目录 id 集合（每 10 轮刷新一次）
                if self._loop_count and self._loop_count % 10 == 0:
                    try:
                        await self._collect_dir_ids()
                    except Exception:
                        pass
                self._loop_count += 1

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[115事件] 拉取出错: {e}")

    _loop_count: int = 0

    def _process_event_item(self, item: dict) -> None:
        """处理单个事件项，判断是否为监控目录内的视频新增。"""
        file_id = item.get("file_id")
        file_name = item.get("file_name", "")
        ico = item.get("ico", "")
        parent_id = str(item.get("parent_id", ""))

        # file_id 去重：已处理过的文件不再处理（防止刮削整理事件导致循环）
        if file_id and str(file_id) in self._processed_file_ids:
            return

        # 检查是否视频文件（ico 字段是扩展名，如 "mp4"）
        if f".{ico.lower()}" not in VIDEO_EXTENSIONS:
            return

        # 路径匹配：parent_id 在监控目录的子目录 id 集合里才处理
        if self._watched_dir_ids and parent_id not in self._watched_dir_ids:
            return

        parent_path = getattr(self, "_directory_paths", {}).get(parent_id)
        if parent_path is None and parent_id == str(self.folder.file_id):
            parent_path = self.folder.path
        if not parent_path:
            return  # Never fabricate a shortened path which can collide.
        virtual_path = f"{parent_path.rstrip('/')}/{file_name}"

        self.detected_meta[virtual_path] = {
            "file_id": str(file_id) if file_id else None,
            "parent_id": parent_id,
            "size": item.get("file_size", 0),
        }
        self.on_file_detected(virtual_path, self.folder)
        if file_id:
            self._remember_processed_file_id(str(file_id))
        logger.info(f"[115事件] 检测到新文件: {file_name}")


class WatcherService:
    """Service for folder watching and auto-scraping."""

    def __init__(self, db_path: Path | None = None):
        """Initialize watcher service."""
        self.db_path = db_path or DATABASE_PATH
        self._repo = WatcherRepository(db_path)
        self._status = WatcherStatus.STOPPED
        self._running = False
        self._strategies: dict[str, WatchStrategy] = {}  # folder_id -> strategy
        self._pending_files: dict[str, PendingFile] = {}
        self._last_detection: datetime | None = None
        self._on_files_detected: Callable[[WatcherNotification], None] | None = None
        self._process_task: asyncio.Task | None = None
        self._initial_scan_task: asyncio.Task | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._pending_lock = asyncio.Lock()

    async def _ensure_db(self) -> None:
        """确保监控目录表可用并完成旧库列迁移。"""
        await self._repo.ensure_schema()

    @staticmethod
    def _validate_folder_path(path: str, provider: str) -> str:
        """Normalize local watcher paths while preserving provider namespaces."""
        if provider not in {"local", "115"}:
            raise PathSecurityError(f"不支持的存储提供方: {provider}")
        if provider == "115":
            if not is_p115_virtual_path(path):
                raise PathSecurityError("115 监控目录必须使用 /115网盘 路径")
            return path.rstrip("/") or "/115网盘"

        normalized = validate_media_path(path)
        if normalized.exists() and not normalized.is_dir():
            raise PathSecurityError(f"监控路径不是目录: {normalized}")
        return str(normalized)

    @staticmethod
    def _validate_output_path(path: str, provider: str) -> str:
        """Validate a watcher output path in its declared local/115 namespace."""
        output_provider = (
            "115"
            if provider == "115" and is_p115_virtual_path(path)
            else "local"
        )
        return WatcherService._validate_folder_path(path, output_provider)

    async def create_folder(self, folder: WatchedFolderCreate) -> WatchedFolder:
        """Create a new watched folder."""
        async with self._lifecycle_lock:
            await self._ensure_db()

            folder = folder.model_copy(
                update={
                    "path": self._validate_folder_path(folder.path, folder.provider),
                    "output_dir": (
                        self._validate_output_path(folder.output_dir, folder.provider)
                        if folder.output_dir
                        else None
                    ),
                }
            )

            folder_id = uuid.uuid4().hex
            now = datetime.now()

            await self._repo.insert_folder(folder_id, folder, now.isoformat())

            new_folder = WatchedFolder(
                id=folder_id,
                path=folder.path,
                enabled=folder.enabled,
                mode=folder.mode,
                scan_interval_seconds=folder.scan_interval_seconds,
                file_stable_seconds=folder.file_stable_seconds,
                auto_scrape=folder.auto_scrape,
                output_dir=folder.output_dir,
                provider=folder.provider,
                file_id=folder.file_id,
                last_scan=None,
                created_at=now,
            )

            # 如果服务正在运行且文件夹启用，立即启动监控
            if self._running and folder.enabled:
                await self._start_folder_watch(new_folder)

            return new_folder

    async def list_folders(self) -> tuple[list[WatchedFolder], int]:
        """List all watched folders."""
        await self._ensure_db()

        rows, total = await self._repo.list_folders()
        folders = [self._row_to_folder(row) for row in rows]
        return folders, total

    async def get_folder(self, folder_id: str) -> WatchedFolder | None:
        """Get a watched folder by ID."""
        await self._ensure_db()

        row = await self._repo.get_folder(folder_id)
        if row is None:
            return None

        return self._row_to_folder(row)

    async def update_folder(
        self, folder_id: str, update: WatchedFolderUpdate
    ) -> WatchedFolder | None:
        async with self._lifecycle_lock:
            async with self._pending_lock:
                return await self._update_folder_locked(folder_id, update)

    async def _update_folder_locked(
        self, folder_id: str, update: WatchedFolderUpdate
    ) -> WatchedFolder | None:
        """Update a watched folder."""
        await self._ensure_db()

        folder = await self.get_folder(folder_id)
        if folder is None:
            return None

        provider = update.provider if update.provider is not None else folder.provider
        path = update.path if update.path is not None else folder.path
        output_dir = update.output_dir
        effective_output_dir = (
            output_dir if output_dir is not None else folder.output_dir
        )
        if effective_output_dir:
            self._validate_output_path(effective_output_dir, provider)
        normalized_update = update.model_copy(
            update={
                "path": self._validate_folder_path(path, provider)
                if update.path is not None or update.provider is not None
                else None,
                "output_dir": (
                    self._validate_output_path(output_dir, provider)
                    if output_dir
                    else output_dir
                ),
            }
        )

        await self._repo.update_folder(folder_id, normalized_update)

        updated_folder = await self.get_folder(folder_id)

        # 如果服务正在运行，重启该文件夹的监控
        if self._running and updated_folder:
            await self._restart_folder_watch(updated_folder)

        return updated_folder

    async def delete_folder(self, folder_id: str) -> bool:
        async with self._lifecycle_lock:
            async with self._pending_lock:
                return await self._delete_folder_locked(folder_id)

    async def _delete_folder_locked(self, folder_id: str) -> bool:
        """Delete a watched folder."""
        await self._ensure_db()

        # 先停止该文件夹的监控
        if folder_id in self._strategies:
            await self._stop_folder_watch(folder_id)

        deleted = await self._repo.delete_folder(folder_id)
        for path, pending in list(self._pending_files.items()):
            if pending.folder.id == folder_id:
                self._pending_files.pop(path, None)
        return deleted

    async def replace_folders(self, folders: list[WatchedFolder]) -> None:
        """Replace all watched folders from a validated configuration snapshot."""
        await self._ensure_db()
        async with self._pending_lock:
            await self._repo.replace_folders(folders)
            self._pending_files.clear()

    async def get_status(self) -> WatcherStatusResponse:
        """Get watcher status."""
        return WatcherStatusResponse(
            status=self._status,
            active_watchers=len(self._strategies),
            last_detection=self._last_detection,
            pending_files=len(self._pending_files),
        )

    async def _start_folder_watch(self, folder: WatchedFolder) -> None:
        """启动单个文件夹的监控"""
        if folder.id in self._strategies:
            return
        try:
            normalized_path = self._validate_folder_path(folder.path, folder.provider)
            if folder.output_dir:
                self._validate_output_path(folder.output_dir, folder.provider)
        except PathSecurityError as exc:
            logger.error("拒绝启动越界监控目录 %s: %s", folder.path, exc)
            raise
        if folder.provider == "local":
            folder = folder.model_copy(update={"path": normalized_path})
        # 根据 provider + mode 选择策略
        if folder.provider == "115":
            if folder.mode == WatcherMode.EVENT:
                strategy: WatchStrategy = P115EventStrategy(folder, self._on_file_detected)
            else:
                strategy = P115ScanStrategy(folder, self._on_file_detected)
        elif folder.mode == WatcherMode.REALTIME:
            loop = asyncio.get_running_loop()
            strategy = RealtimeStrategy(folder, self._on_file_detected, loop=loop)
        else:
            strategy = CompatStrategy(folder, self._on_file_detected)
        await strategy.start()
        if not strategy.running:
            raise RuntimeError(
                f"监控目录未能启动: {folder.path} "
                f"(provider={folder.provider}, mode={folder.mode.value})"
            )
        self._strategies[folder.id] = strategy

    async def _stop_folder_watch(self, folder_id: str) -> None:
        """停止单个文件夹的监控"""
        if folder_id in self._strategies:
            await self._strategies[folder_id].stop()
            del self._strategies[folder_id]

    async def _restart_folder_watch(self, folder: WatchedFolder) -> None:
        """重启单个文件夹的监控"""
        await self._stop_folder_watch(folder.id)
        if folder.enabled:
            await self._start_folder_watch(folder)

    async def start(
        self, on_files_detected: Callable[[WatcherNotification], None] | None = None
    ) -> None:
        """Start the watcher service."""
        async with self._lifecycle_lock:
            if self._running:
                return
            if self._strategies:
                await self._stop_locked()
                if self._strategies:
                    raise RuntimeError("仍有监控策略未能停止，拒绝重复启动")

            self._on_files_detected = on_files_detected
            try:
                # 获取所有启用的监控文件夹
                folders, _ = await self.list_folders()
                enabled_folders = [f for f in folders if f.enabled]

                if not enabled_folders:
                    logger.warning("没有启用的监控文件夹")

                # 为每个文件夹启动独立的监控策略；单个目录暂时不可用不阻断其余目录
                started_folders: list[WatchedFolder] = []
                failed_count = 0
                for folder in enabled_folders:
                    try:
                        await self._start_folder_watch(folder)
                        started_folders.append(folder)
                    except Exception as exc:
                        failed_count += 1
                        logger.error(
                            "监控目录启动失败（已跳过，不影响其余目录）path=%s: %s",
                            folder.path,
                            exc,
                        )

                self._running = True
                self._status = WatcherStatus.ERROR if failed_count else WatcherStatus.RUNNING
                self._process_task = asyncio.create_task(self._process_pending_files())
                self._initial_scan_task = asyncio.create_task(
                    self._initial_scan(started_folders, verify_active=True)
                )
            except BaseException:
                await self._stop_locked()
                raise

            logger.info(f"监控服务已启动，共 {len(self._strategies)} 个文件夹")

    async def _resolve_active_scan_folder(
        self, folder: WatchedFolder, *, verify_active: bool
    ) -> WatchedFolder | None:
        if not self._running:
            return None
        if verify_active and folder.id not in self._strategies:
            return None
        current_folder = await self.get_folder(folder.id)
        if current_folder is None:
            return None if verify_active else folder
        if not current_folder.enabled:
            return None
        return current_folder

    async def _initial_scan(
        self,
        folders: list[WatchedFolder],
        *,
        verify_active: bool = False,
    ) -> None:
        """启动时执行一次全量扫描，跳过已有待处理任务的文件"""
        from server.application.scrape_job_service import ScrapeJobService

        try:
            scrape_service = ScrapeJobService(db_path=self.db_path)
        except TypeError:
            scrape_service = ScrapeJobService()
        pending_paths = await scrape_service.get_pending_file_paths()
        logger.info(f"已有 {len(pending_paths)} 个待处理任务，初始扫描将跳过这些文件")

        for folder in folders:
            current_folder = await self._resolve_active_scan_folder(
                folder, verify_active=verify_active
            )
            if current_folder is None:
                logger.info("跳过已禁用或已删除的初始监控目录: %s", folder.path)
                continue
            folder = current_folder
            try:
                safe_folder_path = await run_file_io(self._validate_folder_path,
                    folder.path,
                    folder.provider,
                )
                if folder.output_dir:
                    self._validate_output_path(folder.output_dir, folder.provider)
            except PathSecurityError as exc:
                logger.error("跳过越界或无效的初始监控目录 %s: %s", folder.path, exc)
                continue

            # 115 网盘目录：用 P115Service 扫描（不走本地 os.walk）
            if folder.provider == "115":
                await self._initial_scan_p115(folder, pending_paths, verify_active=verify_active)
                continue

            try:
                snapshot = await run_file_io(_local_scan_snapshot, safe_folder_path)
            except Exception:
                logger.exception("初始监控扫描失败: %s", folder.path)
                continue
            stable_files: list[DetectedFile] = []
            current_time = time.time()
            async with self._pending_lock:
                still_active = await self._resolve_active_scan_folder(
                    folder, verify_active=verify_active
                )
                if still_active is None:
                    continue
                folder = still_active
                for filepath, size, modified_at, *_ in snapshot:
                    if filepath in pending_paths:
                        continue
                    if current_time - modified_at >= folder.file_stable_seconds:
                        stable_files.append(DetectedFile(
                            path=filepath, detected_at=datetime.now(),
                            file_size=size, stable=True,
                        ))
                    else:
                        self._pending_files[filepath] = PendingFile(
                            path=filepath, detected_at=current_time,
                            folder=folder, file_size=size,
                        )

            await self._repo.update_last_scan(folder.id, datetime.now().isoformat())

            if stable_files and folder.auto_scrape:
                logger.info(f"初始扫描发现 {len(stable_files)} 个稳定文件")
                completed = await self._create_jobs_for_files(stable_files, folder)
                async with self._pending_lock:
                    if await self._resolve_active_scan_folder(folder, verify_active=verify_active) is not None:
                        self._queue_failed_files(stable_files, folder, completed)

    async def _initial_scan_p115(
        self,
        folder: WatchedFolder,
        pending_paths: set[str],
        *,
        verify_active: bool = False,
    ) -> None:
        """启动时扫描 115 目录（不走本地 os.walk）。"""
        try:
            from server.domain.integration.p115_service import P115Service
            from server.domain.system.config_service import ConfigService
            svc = P115Service(ConfigService(db_path=self.db_path))
            entries = await svc.scan_folder(path=folder.path, file_id=folder.file_id)
        except Exception as e:
            logger.warning(f"[115监控] 初始扫描失败（可能未登录）: {e}")
            return

        still_active = await self._resolve_active_scan_folder(
            folder, verify_active=verify_active
        )
        if still_active is None:
            return
        folder = still_active

        stable_files: list[DetectedFile] = []
        for entry in entries:
            file_path = entry.get("path", "")
            if file_path in pending_paths:
                continue
            stable_files.append(
                DetectedFile(
                    path=file_path,
                    detected_at=datetime.now(),
                    file_size=entry.get("size") or 0,
                    stable=True,
                    file_id=entry.get("file_id"),
                    parent_id=entry.get("parent_id"),
                )
            )

        await self._repo.update_last_scan(folder.id, datetime.now().isoformat())

        if stable_files and folder.auto_scrape:
            logger.info(f"[115监控] 初始扫描发现 {len(stable_files)} 个文件")
            completed = await self._create_jobs_for_files(stable_files, folder)
            async with self._pending_lock:
                if await self._resolve_active_scan_folder(folder, verify_active=verify_active) is not None:
                    self._queue_failed_files(stable_files, folder, completed)

    def _on_file_detected(self, path: str, folder: WatchedFolder) -> None:
        """文件检测回调"""
        self._last_detection = datetime.now()
        meta = self._get_p115_meta(folder.id, path) if folder.provider == "115" else None
        existing = self._pending_files.get(path)
        self._pending_files[path] = PendingFile(
            path=path,
            detected_at=time.time(),
            folder=folder,
            file_id=(meta.get("file_id") if meta else None)
            or (existing.file_id if existing else None),
            parent_id=(meta.get("parent_id") if meta else None)
            or (existing.parent_id if existing else None),
            file_size=(
                (meta.get("size") or 0) if meta else 0
            ) or (existing.file_size if existing else 0),
        )
        logger.info(f"文件加入待处理队列: {path}")

    def _get_p115_meta(self, folder_id: str, file_path: str) -> dict | None:
        """从 P115 策略的 detected_meta 获取文件的 file_id/parent_id。"""
        strategy = self._strategies.get(folder_id)
        if strategy and isinstance(strategy, (P115ScanStrategy, P115EventStrategy)):
            return strategy.detected_meta.get(file_path)
        return None

    def _discard_p115_meta(self, folder_id: str, file_path: str) -> None:
        strategy = self._strategies.get(folder_id)
        if strategy and isinstance(strategy, (P115ScanStrategy, P115EventStrategy)):
            strategy.detected_meta.pop(file_path, None)

    def _remove_pending_paths(self, paths: set[str], folder: WatchedFolder, snapshot) -> None:
        """Remove only files whose handoff is complete or no longer possible."""
        for path in paths:
            if self._pending_files.get(path) is not snapshot.get(path):
                continue
            self._pending_files.pop(path, None)
            if folder.provider == "115":
                self._discard_p115_meta(folder.id, path)

    def _queue_failed_files(
        self,
        files: list[DetectedFile],
        folder: WatchedFolder,
        completed: set[str],
    ) -> None:
        """Keep initial-scan files whose jobs were not accepted for retry."""
        retry_at = time.time()
        for file in files:
            if file.path in completed:
                continue
            self._pending_files[file.path] = PendingFile(
                path=file.path,
                detected_at=retry_at,
                folder=folder,
                file_id=file.file_id,
                parent_id=file.parent_id,
                file_size=file.file_size,
            )

    async def _process_pending_once(self) -> None:
        async with self._pending_lock:
            await self._process_pending_locked()

    async def _process_pending_locked(self) -> None:
        """Process one stable-file batch without dropping failed handoffs."""
        if not self._pending_files:
            return

        current_time = time.time()
        stable_by_folder: dict[str, tuple[list[DetectedFile], WatchedFolder]] = {}
        missing_local_paths: set[str] = set()

        snapshot = self._pending_files.copy()
        for path, pending in snapshot.items():
            folder = await self.get_folder(pending.folder.id)
            if self._pending_files.get(path) is not pending:
                continue
            if (folder is None or not folder.enabled
                    or folder.path != pending.folder.path
                    or folder.provider != pending.folder.provider
                    or folder.file_id != pending.folder.file_id):
                self._pending_files.pop(path, None)
                continue
            pending.folder = folder
            if current_time - pending.detected_at < folder.file_stable_seconds:
                continue

            if folder.provider == "115":
                # Keep provider metadata in the pending entry until the job is
                # accepted. This survives transient job/config failures.
                meta = self._get_p115_meta(folder.id, pending.path)
                if meta:
                    pending.file_id = pending.file_id or meta.get("file_id")
                    pending.parent_id = pending.parent_id or meta.get("parent_id")
                    pending.file_size = pending.file_size or meta.get("size") or 0
                key = folder.id
                if key not in stable_by_folder:
                    stable_by_folder[key] = ([], folder)
                stable_by_folder[key][0].append(
                    DetectedFile(
                        path=pending.path,
                        detected_at=datetime.now(),
                        file_size=pending.file_size,
                        stable=True,
                        file_id=pending.file_id,
                        parent_id=pending.parent_id,
                    )
                )
                continue

            try:
                stat = await run_file_io(Path(pending.path).stat)
                if current_time - stat.st_mtime < folder.file_stable_seconds:
                    continue
                key = folder.id
                if key not in stable_by_folder:
                    stable_by_folder[key] = ([], folder)
                stable_by_folder[key][0].append(
                    DetectedFile(
                        path=pending.path,
                        detected_at=datetime.now(),
                        file_size=stat.st_size,
                        stable=True,
                    )
                )
            except FileNotFoundError:
                missing_local_paths.add(path)
            except OSError as exc:
                pending.detected_at = current_time
                logger.warning("暂时无法读取监控文件，稍后重试 %s: %s", path, exc)

        for path in missing_local_paths:
            if self._pending_files.get(path) is snapshot[path]:
                self._pending_files.pop(path, None)

        for files, folder in stable_by_folder.values():
            paths = {file.path for file in files}
            if not folder.auto_scrape:
                self._remove_pending_paths(paths, folder, snapshot)
                continue

            logger.info(f"处理 {len(files)} 个稳定文件 (folder={folder.path})")
            completed = await self._create_jobs_for_files(files, folder)
            self._remove_pending_paths(completed, folder, snapshot)

            # Back off failed files until the next stability interval instead
            # of retrying them on every five-second watcher tick.
            for file in files:
                if file.path not in completed:
                    pending = self._pending_files.get(file.path)
                    if pending is snapshot[file.path]:
                        pending.detected_at = current_time

    async def _process_pending_files(self) -> None:
        """处理待处理文件的后台任务"""
        while self._running:
            try:
                await asyncio.sleep(5)
                await self._process_pending_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception(
                    "处理待处理文件时出错 pending=%s strategies=%s",
                    len(self._pending_files),
                    len(self._strategies),
                )

    async def stop(self, *, require_clean: bool = False) -> None:
        """Stop the watcher service."""
        async with self._lifecycle_lock:
            await self._stop_locked()
            if require_clean and self._strategies:
                raise RuntimeError("仍有监控策略未能停止")

    async def _stop_locked(self) -> None:
        """Stop watcher resources while the lifecycle lock is held."""
        self._running = False
        self._status = WatcherStatus.STOPPED

        tasks = [
            task
            for task in (self._process_task, self._initial_scan_task)
            if task is not None
        ]
        self._process_task = None
        self._initial_scan_task = None
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        strategies = list(self._strategies.items())
        self._strategies.clear()
        results = await asyncio.gather(
            *(strategy.stop() for _, strategy in strategies),
            return_exceptions=True,
        )
        for (folder_id, strategy), result in zip(strategies, results):
            if isinstance(result, BaseException):
                self._strategies[folder_id] = strategy
                self._status = WatcherStatus.ERROR
                logger.error(
                    "停止监控策略失败 folder=%s path=%s: %s",
                    folder_id,
                    strategy.folder.path,
                    result,
                )

        if self._status == WatcherStatus.ERROR:
            logger.warning("监控服务停止时仍有未清理的策略")
        else:
            logger.info("监控服务已停止")

    async def _create_jobs_for_files(
        self, files: list[DetectedFile], folder: WatchedFolder | None = None
    ) -> set[str]:
        """为检测到的文件创建刮削任务。

        folder.output_dir 优先于全局整理目录配置。
        """
        from server.application.organize_filters import OrganizeFilter
        from server.application.scrape_job_service import ScrapeJobService
        from server.domain.system.config_service import ConfigService
        from server.domain.system.config_service import ORGANIZE_CONFIG_KEY
        from server.models.scrape_job import ScrapeJobCreate, ScrapeJobSource
        from server.models.organize import OrganizeMode
        from server.models.manual_job import ManualJobAdvancedSettings

        try:
            try:
                config_service = ConfigService(db_path=self.db_path)
            except TypeError:
                # Keep lightweight injected config doubles compatible.
                config_service = ConfigService()
            organize_config = await config_service.get_organize_config()
        except Exception:
            logger.exception("读取整理配置失败，监控文件将保留等待重试")
            return set()

        # 优先用 folder 独立配置，回退全局配置
        organize_dir = folder.output_dir if folder and folder.output_dir else organize_config.organize_dir
        metadata_dir = organize_config.metadata_dir
        link_mode = organize_config.organize_mode  # 读取整理模式配置
        organize_filter = None
        exists_config = getattr(config_service, "exists", None)
        has_saved_config = (
            await exists_config(ORGANIZE_CONFIG_KEY)
            if exists_config is not None
            else False
        )
        if has_saved_config:
            organize_filter = OrganizeFilter.from_global_config(organize_config)

        if not organize_dir:
            logger.warning("未配置整理目录，跳过创建任务")
            return set()

        try:
            scrape_service = ScrapeJobService(db_path=self.db_path)
        except TypeError:
            scrape_service = ScrapeJobService()

        # 对 115 folder 预解析 output_locator（整理目标目录的 115 file_id）
        from server.models.storage import StorageLocator, StorageProvider
        output_locator = None
        if (
            folder
            and folder.provider == "115"
            and organize_dir
            and is_p115_virtual_path(organize_dir)
        ):
            try:
                from server.domain.integration.p115_service import P115Service
                p115_svc = P115Service(config_service)
                out_dir_id = await p115_svc.resolve_directory_id_by_path(organize_dir)
                output_locator = StorageLocator(
                    provider=StorageProvider.P115,
                    path=organize_dir,
                    file_id=out_dir_id,
                    is_dir=True,
                )
            except Exception as e:
                logger.warning(f"[115监控] 解析输出目录失败: {e}")

        completed: set[str] = set()
        for file in files:
            try:
                if organize_filter is not None and not organize_filter.allows(
                    Path(file.path).name,
                    file.file_size,
                ):
                    logger.info("监控文件按整理过滤跳过: %s", file.path)
                    completed.add(file.path)
                    continue

                logger.info(f"为文件创建刮削任务: {file.path}")

                # 115 源文件构造 file_locator（携带 file_id 以便刮削下载/在线处理）
                file_locator = None
                if folder and folder.provider == "115" and file.file_id:
                    file_locator = StorageLocator(
                        provider=StorageProvider.P115,
                        path=file.path,
                        file_id=file.file_id,
                        parent_id=file.parent_id or folder.file_id,
                        is_dir=False,
                    )

                # A configured 115 watcher is itself the user's authorization
                # to process new cloud files. Local output is copy-only, and
                # provider-incompatible link modes are normalized to copy.
                allow_local_output = bool(
                    file_locator
                    and file_locator.provider == StorageProvider.P115
                    and not is_p115_virtual_path(organize_dir)
                )
                effective_link_mode = link_mode
                if file_locator and file_locator.provider == StorageProvider.P115:
                    if allow_local_output and link_mode != OrganizeMode.COPY:
                        effective_link_mode = OrganizeMode.COPY
                        logger.warning(
                            "115 监控源下载到本地仅支持复制，任务将改用复制模式: %s",
                            file.path,
                        )
                    elif not allow_local_output and link_mode not in (
                        OrganizeMode.COPY,
                        OrganizeMode.MOVE,
                    ):
                        effective_link_mode = OrganizeMode.COPY
                        logger.warning(
                            "115 监控源不支持 %s，任务将改用复制模式: %s",
                            link_mode.value,
                            file.path,
                        )

                job_create = ScrapeJobCreate(
                    file_path=file.path,
                    output_dir=organize_dir,
                    metadata_dir=metadata_dir,
                    file_locator=file_locator,
                    output_locator=output_locator,
                    allow_local_output=allow_local_output,
                    link_mode=effective_link_mode,
                    source=ScrapeJobSource.WATCHER,
                    advanced_settings=ManualJobAdvancedSettings(
                        delete_empty_parent=bool(
                            getattr(organize_config, "auto_clean_source", False)
                        ),
                    ),
                )
                created = await scrape_service.create_job(job_create)
                if created is None and file_locator:
                    prior = await scrape_service.get_pending_job_by_path(file.path)
                    if prior and prior.file_locator and prior.file_locator.file_id != file_locator.file_id:
                        continue
                completed.add(file.path)
            except Exception:
                logger.exception("创建监控刮削任务失败，将保留等待重试: %s", file.path)
        return completed

    def _row_to_folder(self, row) -> WatchedFolder:
        """Convert database row to WatchedFolder."""
        path = row["path"]
        path_is_p115 = is_p115_virtual_path(path)
        inferred_provider: WatcherProvider = "115" if path_is_p115 else "local"
        stored_provider = (
            row["provider"] if "provider" in row.keys() else inferred_provider
        )
        provider: WatcherProvider = inferred_provider
        if stored_provider != inferred_provider:
            logger.warning(
                "已修正旧监控目录的存储类型 path=%s provider=%s -> %s",
                path,
                stored_provider,
                inferred_provider,
            )

        mode_value = row["mode"] if "mode" in row.keys() else "realtime"
        try:
            mode = WatcherMode(mode_value or WatcherMode.REALTIME.value)
        except (TypeError, ValueError):
            mode = WatcherMode.COMPAT
            logger.warning("已修正旧监控目录的无效模式 path=%s mode=%s", path, mode_value)
        if provider == "115" and mode == WatcherMode.REALTIME:
            mode = WatcherMode.COMPAT
            logger.warning("已将 115 监控目录的实时模式降级为兼容模式: %s", path)
        elif provider == "local" and mode == WatcherMode.EVENT:
            mode = WatcherMode.COMPAT
            logger.warning("已将本地监控目录的事件模式降级为兼容模式: %s", path)

        output_dir = row["output_dir"] if "output_dir" in row.keys() else None
        if provider == "local" and output_dir and is_p115_virtual_path(output_dir):
            logger.warning("已忽略本地监控目录不支持的 115 输出目录: %s", output_dir)
            output_dir = None
        file_id = row["file_id"] if "file_id" in row.keys() else None
        return WatchedFolder(
            id=row["id"],
            path=row["path"],
            enabled=bool(row["enabled"]),
            mode=mode,
            scan_interval_seconds=row["scan_interval_seconds"],
            file_stable_seconds=row["file_stable_seconds"],
            auto_scrape=bool(row["auto_scrape"]),
            output_dir=output_dir,
            provider=provider,
            file_id=file_id,
            last_scan=datetime.fromisoformat(row["last_scan"]) if row["last_scan"] else None,
            created_at=datetime.fromisoformat(row["created_at"]) if row["created_at"] else None,
        )
