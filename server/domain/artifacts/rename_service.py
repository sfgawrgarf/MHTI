"""Rename service for organizing video files."""

import logging
import os
import shutil
from pathlib import Path

from server.common.path_security import (
    PathSecurityError,
    validate_internal_staging_path,
    validate_media_path,
    validate_scrape_source,
    validate_output_entry,
)
from server.infrastructure.log_security import safe_log_value
from server.infrastructure.file_operations import publish_file
from server.models.organize import OrganizeMode
from server.models.rename import (
    BatchRenameRequest,
    BatchRenameResponse,
    RenamePreview,
    RenameRequest,
    RenameResult,
)
from server.domain.system.template_service import TemplateService
from server.models.storage import is_p115_virtual_path

logger = logging.getLogger(__name__)


class RenameService:
    """Service for renaming and organizing video files."""

    def __init__(self, template_service: TemplateService | None = None) -> None:
        """Initialize the rename service."""
        self._template_service = template_service or TemplateService()

    @staticmethod
    def _is_same_filesystem_entry(source_path: Path, dest_path: Path) -> bool:
        """Return whether source and destination refer to the same filesystem entry."""
        if dest_path == source_path:
            return True
        if source_path.is_symlink() or dest_path.is_symlink():
            try:
                return os.path.samestat(os.lstat(source_path), os.lstat(dest_path))
            except OSError:
                return False
        try:
            return os.path.samefile(source_path, dest_path)
        except OSError:
            return False

    def preview_rename(
        self,
        request: RenameRequest,
        *,
        allow_staged_source: bool = False,
    ) -> RenamePreview:
        """Preview a rename operation without executing it.

        Args:
            request: Rename request with source and metadata.

        Returns:
            Preview of the rename operation.
        """
        is_virtual = is_p115_virtual_path(request.source_path)
        if is_virtual:
            source_path = Path(request.source_path)
        elif allow_staged_source:
            try:
                source_path = validate_internal_staging_path(request.source_path)
            except PathSecurityError:
                source_path = validate_media_path(request.source_path)
        else:
            source_path = validate_media_path(request.source_path)
        extension = source_path.suffix
        active_template = request.naming_template or self._template_service.get_active_template()

        # Build template data
        data = self._build_template_data(request)

        # Generate new filename
        episode_template = active_template.episode_file
        new_filename = self._template_service.format_filename(episode_template, data)
        new_filename = self._template_service.sanitize_filename(new_filename)
        new_filename = f"{new_filename}{extension}"

        # Generate folder structure
        series_folder = self._template_service.format_filename(
            active_template.series_folder, data
        )
        series_folder = self._template_service.sanitize_filename(series_folder)
        # 如果没有年份，移除空括号
        series_folder = series_folder.replace(" ()", "")

        season_folder = self._template_service.format_filename(
            active_template.season_folder, data
        )
        season_folder = self._template_service.sanitize_filename(season_folder)

        # Determine output directory
        if request.output_dir:
            base_dir = Path(request.output_dir)
        else:
            base_dir = source_path.parent

        dest_folder = base_dir / series_folder / season_folder
        dest_path = dest_folder / new_filename

        # Determine which directories need to be created
        will_create_dirs = []
        if not is_p115_virtual_path(str(dest_folder)):
            safe_base_dir = validate_media_path(str(base_dir))
            dest_folder = validate_media_path(str(dest_folder))
            dest_path = validate_output_entry(dest_path)
            check_dir = dest_folder
            while check_dir.is_relative_to(safe_base_dir):
                will_create_dirs.insert(0, str(check_dir))
                if check_dir == safe_base_dir:
                    break
                check_dir = check_dir.parent

        return RenamePreview(
            source_path=str(source_path),
            dest_path=str(dest_path),
            dest_folder=str(dest_folder),
            new_filename=new_filename,
            will_create_dirs=will_create_dirs,
        )

    def resolve_destination_path(
        self, request: RenameRequest, *, allow_staged_source: bool = False,
    ) -> Path:
        """Resolve the final local destination without publishing the media."""
        preview = self.preview_rename(request, allow_staged_source=allow_staged_source)
        if is_p115_virtual_path(preview.dest_path):
            return Path(preview.dest_path)

        dest_path = validate_output_entry(Path(preview.dest_path))
        source_path: Path | None = None
        if not is_p115_virtual_path(preview.source_path):
            if allow_staged_source:
                try:
                    source_path = validate_internal_staging_path(preview.source_path)
                except PathSecurityError:
                    source_path = validate_media_path(preview.source_path)
            else:
                source_path = validate_media_path(preview.source_path)

        same_entry = (
            source_path is not None
            and self._is_same_filesystem_entry(source_path, dest_path)
        )
        if (
            request.conflict_action == "rename"
            and not same_entry
            and (dest_path.exists() or dest_path.is_symlink())
        ):
            dest_path = validate_output_entry(self._next_available_path(dest_path))
        return dest_path

    def execute_rename(
        self,
        request: RenameRequest,
        create_backup: bool = False,
        allow_staged_source: bool = False,
        destination_override: Path | None = None,
    ) -> RenameResult:
        """Execute a rename operation.

        Args:
            request: Rename request with source and metadata.
            create_backup: Whether to create a backup of the original file.

        Returns:
            Result of the rename operation.
        """
        if is_p115_virtual_path(request.source_path) or (
            request.output_dir is not None and is_p115_virtual_path(request.output_dir)
        ):
            return RenameResult(
                source_path=request.source_path,
                dest_path="",
                success=False,
                error="115 虚拟路径必须通过存储提供方执行整理",
            )

        try:
            if allow_staged_source:
                try:
                    source_path = validate_internal_staging_path(
                        request.source_path,
                    )
                    if not source_path.is_file():
                        raise PathSecurityError("临时整理源必须是文件")
                except PathSecurityError:
                    source_path = validate_media_path(
                        request.source_path,
                        must_exist=True,
                        require_file=True,
                    )
            else:
                validate_scrape_source(
                    request.source_path,
                    request.link_mode,
                    must_exist=True,
                    require_file=True,
                )
                source_path = validate_media_path(
                    request.source_path,
                    must_exist=True,
                    require_file=True,
                )
        except PathSecurityError as exc:
            return RenameResult(
                source_path=request.source_path,
                dest_path="",
                success=False,
                error=str(exc),
            )

        logger.info("execute_rename: 源文件 = %s", safe_log_value(source_path))

        # Check source exists
        if not source_path.exists():
            logger.error("源文件不存在: %s", safe_log_value(source_path))
            return RenameResult(
                source_path=str(source_path),
                dest_path="",
                success=False,
                error=f"Source file not found: {source_path}",
            )

        # Get preview for paths
        try:
            preview = self.preview_rename(
                request,
                allow_staged_source=allow_staged_source,
            )
        except (PathSecurityError, ValueError) as exc:
            return RenameResult(
                source_path=str(source_path),
                dest_path="",
                success=False,
                error=str(exc),
            )
        dest_path = Path(destination_override) if destination_override is not None else Path(preview.dest_path)
        dest_folder = dest_path.parent

        if is_p115_virtual_path(str(dest_path)):
            return RenameResult(
                source_path=str(source_path),
                dest_path="",
                success=False,
                error="115 虚拟路径必须通过存储提供方执行整理",
            )

        try:
            dest_path = validate_output_entry(dest_path)
            dest_folder = dest_path.parent
        except PathSecurityError as exc:
            return RenameResult(
                source_path=str(source_path),
                dest_path=str(dest_path),
                success=False,
                error=str(exc),
            )

        logger.info("execute_rename: 目标文件夹 = %s", safe_log_value(dest_folder))
        logger.info("execute_rename: 目标路径 = %s", safe_log_value(dest_path))

        try:
            # Create destination directory
            dest_folder.mkdir(parents=True, exist_ok=True)
            logger.info("execute_rename: 目录已创建/存在")

            # Create backup if requested
            backup_path = None
            if create_backup:
                backup_path = self._create_backup(source_path)

            # A conflict is safe-by-default. Only an explicit user action may
            # replace the target or select the next available filename.
            target_exists = dest_path.exists() or dest_path.is_symlink()
            same_entry = target_exists and self._is_same_filesystem_entry(
                source_path, dest_path
            )
            if target_exists and not same_entry:
                if request.conflict_action == "rename" and destination_override is None:
                    dest_path = validate_output_entry(self._next_available_path(dest_path))
                    logger.info("目标文件已存在，使用重命名目标: %s", safe_log_value(dest_path))
                elif request.conflict_action == "overwrite":
                    if dest_path.is_dir() and not dest_path.is_symlink():
                        return RenameResult(
                            source_path=str(source_path),
                            dest_path=str(dest_path),
                            success=False,
                            error=f"Destination path is a directory: {dest_path}",
                            backup_path=backup_path,
                        )
                    logger.warning("用户确认覆盖目标文件: %s", safe_log_value(dest_path))
                else:
                    logger.warning("目标文件已存在: %s", safe_log_value(dest_path))
                    return RenameResult(
                        source_path=str(source_path),
                        dest_path=str(dest_path),
                        success=False,
                        error=f"Destination file already exists: {dest_path}",
                        backup_path=backup_path,
                    )

            # Move/rename the file based on link_mode
            logger.info(
                "execute_rename: 正在处理文件，模式: %s...",
                safe_log_value(request.link_mode or "move(默认)"),
            )
            if request.conflict_action == "overwrite":
                publish_file(source_path, dest_path, request.link_mode, overwrite=True)
            else:
                self._execute_file_operation(source_path, dest_path, request.link_mode)
            logger.info("execute_rename: 文件处理成功!")

            return RenameResult(
                source_path=str(source_path),
                dest_path=str(dest_path),
                success=True,
                backup_path=backup_path,
            )

        except FileExistsError:
            return RenameResult(source_path=str(source_path), dest_path=str(dest_path), success=False,
                                error=f"Destination file already exists: {dest_path}")
        except PermissionError as e:
            logger.error("权限错误: %s", safe_log_value(e))
            return RenameResult(
                source_path=str(source_path),
                dest_path=str(dest_path),
                success=False,
                error=f"Permission denied: {e}",
            )
        except OSError as e:
            logger.error("OS 错误: %s", safe_log_value(e))
            return RenameResult(
                source_path=str(source_path),
                dest_path=str(dest_path),
                success=False,
                error=f"OS error: {e}",
            )

    @staticmethod
    def _next_available_path(path: Path) -> Path:
        """Choose a sibling filename without overwriting an existing path."""
        counter = 1
        candidate = path
        while candidate.exists() or candidate.is_symlink():
            candidate = path.with_name(f"{path.stem} ({counter}){path.suffix}")
            counter += 1
        return candidate

    def batch_rename(self, request: BatchRenameRequest) -> BatchRenameResponse:
        """Execute batch rename operations.

        Args:
            request: Batch rename request with items and options.

        Returns:
            Batch rename response with all results.
        """
        results: list[RenameResult] = []
        previews: list[RenamePreview] | None = None

        if request.dry_run:
            previews = []
            for item in request.items:
                preview = self.preview_rename(item)
                previews.append(preview)
                # For dry run, create a "success" result without actually renaming
                results.append(
                    RenameResult(
                        source_path=preview.source_path,
                        dest_path=preview.dest_path,
                        success=True,
                    )
                )
        else:
            for item in request.items:
                result = self.execute_rename(item, create_backup=request.create_backup)
                results.append(result)

        success_count = sum(1 for r in results if r.success)
        failed_count = len(results) - success_count

        return BatchRenameResponse(
            total=len(results),
            success=success_count,
            failed=failed_count,
            results=results,
            previews=previews,
        )

    def _build_template_data(self, request: RenameRequest) -> dict:
        """Build template data dictionary from request.

        Args:
            request: Rename request.

        Returns:
            Dictionary with template variables.
        """
        data = {
            "title": request.title,
            "season": request.season,
            "episode": request.episode,
            "episode_title": request.episode_title or "",
            "year": request.year or "",
            "original_title": request.original_title or request.title,
            "air_date": request.air_date or "",
        }
        return data

    def _create_backup(self, source_path: Path) -> str:
        """Create a backup of the source file.

        Args:
            source_path: Path to the source file.

        Returns:
            Path to the backup file.
        """
        backup_path = source_path.with_suffix(source_path.suffix + ".bak")
        counter = 1
        while backup_path.exists():
            backup_path = source_path.with_suffix(f"{source_path.suffix}.bak{counter}")
            counter += 1

        shutil.copy2(str(source_path), str(backup_path))
        return str(backup_path)

    def _execute_file_operation(
        self,
        source_path: Path,
        dest_path: Path,
        link_mode: OrganizeMode | None,
    ) -> None:
        """根据整理模式执行文件操作。

        Args:
            source_path: 源文件路径
            dest_path: 目标文件路径
            link_mode: 整理模式（copy/move/hardlink/symlink）
        """
        publish_file(source_path, dest_path, link_mode)

    def create_series_structure(
        self,
        output_dir: str,
        title: str,
        seasons: list[int] | None = None,
    ) -> list[str]:
        """Create the standard series folder structure.

        Args:
            output_dir: Base output directory.
            title: Series title.
            seasons: List of season numbers to create (optional).

        Returns:
            List of created directories.
        """
        created_dirs = []
        base_path = validate_media_path(output_dir)

        # Sanitize title
        safe_title = self._template_service.sanitize_filename(title)
        series_path = validate_media_path(str(base_path / safe_title))

        # Create series folder
        series_path.mkdir(parents=True, exist_ok=True)
        created_dirs.append(str(series_path))

        # Create season folders if specified
        if seasons:
            for season_num in seasons:
                season_folder = f"Season {season_num:02d}"
                season_path = validate_media_path(str(series_path / season_folder))
                season_path.mkdir(exist_ok=True)
                created_dirs.append(str(season_path))

        return created_dirs
