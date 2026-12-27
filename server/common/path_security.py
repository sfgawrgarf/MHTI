"""Shared validation for paths and remote image URLs used by file operations."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from pydantic import DirectoryPath, FilePath, TypeAdapter, ValidationError


class PathSecurityError(ValueError):
    """Raised when an API-provided path escapes configured media roots."""


DEFAULT_MEDIA_ROOTS = ("/media", "/output", "/incoming", "/library")
DEFAULT_IMAGE_HOSTS = ("image.tmdb.org",)
_DIRECTORY_PATH_ADAPTER = TypeAdapter(DirectoryPath)
_FILE_PATH_ADAPTER = TypeAdapter(FilePath)


def _configured_media_root_values() -> tuple[str, ...]:
    """Return configured root strings without touching user-selected paths."""
    configured = os.getenv("MHTI_ALLOWED_MEDIA_ROOTS", "")
    values = tuple(value.strip() for value in configured.split(",") if value.strip())
    return values or DEFAULT_MEDIA_ROOTS


def _is_within_root(path: str, root: str) -> bool:
    """Compare normalized absolute path strings with a component boundary."""
    root_prefix = f"{root.rstrip(os.sep)}{os.sep}"
    return path == root or path.startswith(root_prefix)


def allowed_media_roots() -> tuple[Path, ...]:
    """Return normalized roots that file-changing operations may access."""
    return tuple(
        Path(os.path.realpath(os.path.abspath(os.path.normpath(value))))
        for value in _configured_media_root_values()
    )


def validate_media_path(
    raw_path: str,
    *,
    must_exist: bool = False,
    require_file: bool = False,
) -> Path:
    """Resolve a path and ensure it stays under an explicitly allowed media root."""
    if not raw_path or "\x00" in raw_path:
        raise PathSecurityError("路径不能为空或包含非法字符")

    if not os.path.isabs(raw_path):
        raise PathSecurityError("只允许使用绝对路径")

    # Check the lexical path before resolving symlinks. This keeps traversal
    # errors deterministic while still accepting paths below a configured
    # symlink root.
    normalized = os.path.abspath(os.path.normpath(raw_path))
    candidate_roots: list[str] = []
    for configured_root in _configured_media_root_values():
        lexical_root = os.path.abspath(os.path.normpath(configured_root))
        resolved_root = os.path.realpath(lexical_root)
        if _is_within_root(normalized, lexical_root) or _is_within_root(
            normalized,
            resolved_root,
        ):
            candidate_roots.append(resolved_root)
    if not candidate_roots:
        raise PathSecurityError(f"路径不在允许的媒体目录中: {normalized}")

    try:
        resolved_text = os.path.realpath(normalized, strict=must_exist)
    except FileNotFoundError as exc:
        raise PathSecurityError(f"Path not found: {raw_path}") from exc
    except (OSError, RuntimeError) as exc:
        raise PathSecurityError(f"路径无效: {raw_path}") from exc

    if not any(_is_within_root(resolved_text, root) for root in candidate_roots):
        raise PathSecurityError(f"路径不在允许的媒体目录中: {resolved_text}")

    resolved = Path(resolved_text)
    if require_file:
        try:
            resolved = Path(_FILE_PATH_ADAPTER.validate_python(resolved))
        except ValidationError as exc:
            raise PathSecurityError(f"路径不是文件: {resolved}") from exc
    return resolved


def validate_scrape_source(raw_path: str, mode, *, allow_directory: bool = False, **options) -> Path:
    resolved = validate_media_path(raw_path, **options)
    entry = Path(os.path.normpath(raw_path))
    if mode not in (None, "move") or entry == resolved:
        return resolved
    if allow_directory:
        try:
            return Path(_DIRECTORY_PATH_ADAPTER.validate_python(resolved))
        except ValidationError:
            pass  # A file beneath a symlinked directory is still a valid MOVE source.
    if resolved != validate_media_path(str(entry.parent)) / entry.name:
        raise PathSecurityError("移动模式不能将软链接作为输入，请选择原片或复制模式")
    return resolved


def _join_validated_entry(parent: Path, name: str) -> Path:
    """Join a single filename onto an already-validated directory and enforce containment."""
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise PathSecurityError(f"非法文件名: {name}")
    parent_text = os.path.normpath(str(parent))
    prefix = parent_text if parent_text.endswith(os.sep) else f"{parent_text}{os.sep}"
    fullpath = os.path.normpath(os.path.join(parent_text, name))
    if not fullpath.startswith(prefix):
        raise PathSecurityError(f"路径不在允许的媒体目录中: {fullpath}")
    return Path(fullpath)


def validate_output_entry(path: Path) -> Path:
    """Validate the output namespace while retaining the final directory entry."""
    validate_media_path(str(path))
    parent = validate_media_path(str(path.parent))
    return _join_validated_entry(parent, path.name)


def validate_media_directory(raw_path: str) -> Path:
    """Return an existing directory confined to an allowed media root."""
    resolved = validate_media_path(raw_path, must_exist=True)
    try:
        return Path(_DIRECTORY_PATH_ADAPTER.validate_python(resolved))
    except ValidationError as exc:
        raise PathSecurityError(f"路径不是目录: {resolved}") from exc


def validate_media_file_entry(raw_path: str) -> Path:
    """Validate a file target while preserving its final directory entry.

    A delete must remove a selected symlink, not the file it points at. Resolve
    the parent to enforce the directory boundary, but retain the final name.
    """
    if not raw_path or "\x00" in raw_path or not os.path.isabs(raw_path):
        validate_media_path(raw_path, must_exist=True, require_file=True)
    original = Path(os.path.abspath(os.path.normpath(raw_path)))
    parent = validate_media_directory(str(original.parent))
    entry = _join_validated_entry(parent, original.name)
    if entry.is_symlink() and not entry.is_dir():
        return entry
    validate_media_path(raw_path, must_exist=True, require_file=True)
    return entry


def validate_internal_staging_path(raw_path: str) -> Path:
    """Return an existing application-created 115 staging path.

    Staging files are intentionally kept outside the configured media roots,
    so they need a separate, equally strict boundary check before any file
    operation can use them.
    """
    if not raw_path or "\x00" in raw_path:
        raise PathSecurityError("路径不能为空或包含非法字符")
    if not os.path.isabs(raw_path):
        raise PathSecurityError("只允许使用绝对路径")

    try:
        resolved = Path(os.path.realpath(raw_path, strict=True))
        temp_root = Path(tempfile.gettempdir()).resolve()
    except (FileNotFoundError, OSError, RuntimeError) as exc:
        raise PathSecurityError("临时整理源路径无效") from exc

    if not resolved.is_relative_to(temp_root):
        raise PathSecurityError("临时整理源必须位于系统临时目录")
    if not any(
        parent.name.startswith("mhti-115-download-")
        for parent in resolved.parents
        if parent != temp_root
    ):
        raise PathSecurityError("临时整理源目录无效")
    return resolved


def validate_image_url(url: str) -> str:
    """Allow HTTPS image downloads only from configured remote hosts."""
    if any(character in url for character in ("\r", "\n", "\x00")):
        raise PathSecurityError("图片地址包含非法字符")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise PathSecurityError("图片地址必须使用 HTTPS")
    if parsed.username or parsed.password:
        raise PathSecurityError("图片地址不能包含认证信息")
    try:
        port = parsed.port
    except ValueError as exc:
        raise PathSecurityError("图片地址端口无效") from exc
    if port not in (None, 443):
        raise PathSecurityError("图片地址只能使用 HTTPS 默认端口")
    if parsed.fragment:
        raise PathSecurityError("图片地址不能包含片段")

    configured = os.getenv("MHTI_ALLOWED_IMAGE_HOSTS", "")
    hosts = {
        value.strip().lower().rstrip(".")
        for value in configured.split(",")
        if value.strip()
    }
    if not hosts:
        hosts = set(DEFAULT_IMAGE_HOSTS)

    hostname = parsed.hostname.lower().rstrip(".")
    if hostname not in hosts:
        raise PathSecurityError(f"不允许从该主机下载图片: {hostname}")
    return urlunsplit(("https", hostname, parsed.path or "/", parsed.query, ""))
