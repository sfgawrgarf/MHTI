"""Emby integration service."""

from contextlib import asynccontextmanager
import logging
import time
from urllib.parse import quote

import httpx
from server.common.credential_scope import same_credential_scope
from server.infrastructure.http import shared_http_client

from server.infrastructure.log_security import safe_log_value
from server.models.emby import (
    ConflictCheckRequest,
    ConflictCheckResult,
    ConflictType,
    EmbyConfig,
    EmbyConfigRequest,
    EmbyEpisodeMatch,
    EmbyLibrary,
    EmbySeriesMatch,
    EmbyStatus,
    EmbyTestResponse,
)
from server.domain.system.config_service import ConfigService

logger = logging.getLogger(__name__)
MAX_EMBY_PAGES = 500
MAX_EMBY_ITEMS = 50_000


class _ScopedEmbyClient:
    """Thin per-request wrapper around a pooled AsyncClient carrying Emby base URL and auth headers."""

    def __init__(self, client: httpx.AsyncClient, *, base_url: str, headers: dict[str, str]) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._headers = headers

    async def get(self, url: str, *, params: dict | None = None, headers: dict[str, str] | None = None):
        merged_headers = {**self._headers, **(headers or {})}
        target = url if url.startswith(("http://", "https://")) else f"{self._base_url}/{url.lstrip('/')}"
        return await self._client.get(target, params=params, headers=merged_headers)


class EmbyService:
    """Emby 媒体服务器集成服务"""

    def __init__(self, config_service: ConfigService):
        """Initialize with explicit dependency."""
        self.config_service = config_service

    def _get_client(self, config: EmbyConfig) -> httpx.AsyncClient:
        """获取 HTTP 客户端"""
        headers = {
            "X-Emby-Token": config.api_key,
            "Accept": "application/json",
        }
        return httpx.AsyncClient(
            base_url=config.server_url.rstrip("/"),
            headers=headers,
            timeout=config.timeout,
        )

    @asynccontextmanager
    async def _client_session(self, config: EmbyConfig):
        """复用全局连接池发起 Emby 请求，同时兼容单测对 _get_client 的 monkeypatch。"""
        if "_get_client" in self.__dict__ or type(self)._get_client is not EmbyService._get_client:
            async with self._get_client(config) as client:
                yield client
            return
        headers = {
            "X-Emby-Token": config.api_key,
            "Accept": "application/json",
        }
        async with shared_http_client(timeout=config.timeout) as pooled:
            yield _ScopedEmbyClient(
                pooled,
                base_url=config.server_url.rstrip("/"),
                headers=headers,
            )

    async def get_config(self) -> EmbyConfig:
        """获取 Emby 配置"""
        return await self.config_service.get_emby_config()

    async def save_config(self, config: EmbyConfig) -> None:
        """保存 Emby 配置"""
        await self.config_service.save_emby_config(config)

    async def build_config_from_request(self, request: EmbyConfigRequest) -> EmbyConfig:
        """从请求构建 EmbyConfig：未提供 api_key 时沿用已保存值。"""
        api_key = request.api_key
        if not api_key:
            saved_config = await self.get_config()
            if saved_config.api_key and not same_credential_scope(saved_config.server_url, request.server_url):
                raise ValueError("服务器地址已变更，请重新输入 API 密钥")
            api_key = saved_config.api_key

        return EmbyConfig(
            enabled=request.enabled,
            server_url=request.server_url,
            api_key=api_key,
            user_id=request.user_id,
            library_ids=request.library_ids,
            check_before_scrape=request.check_before_scrape,
            timeout=request.timeout,
        )

    async def build_test_config(self, request: EmbyConfigRequest) -> EmbyConfig:
        """构建连接测试配置：支持 __USE_SAVED__ 占位符沿用已保存的 api_key。"""
        api_key = request.api_key
        if api_key == "__USE_SAVED__":
            saved_config = await self.get_config()
            if saved_config.api_key and not same_credential_scope(saved_config.server_url, request.server_url):
                raise ValueError("服务器地址已变更，请重新输入 API 密钥")
            api_key = saved_config.api_key

        return EmbyConfig(
            enabled=True,
            server_url=request.server_url,
            api_key=api_key,
            user_id=request.user_id,
            library_ids=request.library_ids,
            check_before_scrape=request.check_before_scrape,
            timeout=request.timeout,
        )

    async def get_status(self) -> EmbyStatus:
        """获取 Emby 连接状态"""
        config = await self.get_config()
        if not config.enabled or not config.server_url or not config.api_key:
            return EmbyStatus(is_configured=False)
        return EmbyStatus(is_configured=True)

    async def test_connection(self) -> EmbyTestResponse:
        """测试 Emby 连接（使用已保存的配置）"""
        config = await self.get_config()
        return await self.test_connection_with_config(config)

    async def test_connection_with_config(self, config: EmbyConfig) -> EmbyTestResponse:
        """测试 Emby 连接（使用传入的配置）"""
        if not config.server_url or not config.api_key:
            return EmbyTestResponse(
                success=False,
                message="请先配置服务器地址和 API 密钥",
            )

        start_time = time.time()
        try:
            async with self._client_session(config) as client:
                # 获取服务器信息
                resp = await client.get("/System/Info/Public")
                resp.raise_for_status()
                info = resp.json()

                # 获取媒体库列表
                libraries = await self._get_libraries(client, config.user_id)

                latency = int((time.time() - start_time) * 1000)
                return EmbyTestResponse(
                    success=True,
                    message="连接成功",
                    server_name=info.get("ServerName"),
                    server_version=info.get("Version"),
                    libraries=libraries,
                    latency_ms=latency,
                )
        except httpx.TimeoutException:
            return EmbyTestResponse(success=False, message="连接超时")
        except httpx.RequestError as e:
            return EmbyTestResponse(success=False, message=f"连接失败: {str(e)}")
        except Exception as e:
            return EmbyTestResponse(success=False, message=f"错误: {str(e)}")

    async def _get_libraries(
        self, client: httpx.AsyncClient, user_id: str = ""
    ) -> list[EmbyLibrary]:
        """获取媒体库列表"""
        try:
            if user_id:
                # 使用用户视图 API，返回数据包含 ChildCount
                resp = await client.get(f"/Users/{quote(user_id, safe='')}/Views")
                resp.raise_for_status()
                data = resp.json()

                libraries = []
                items = data.get("Items", [])
                for item in items:
                    lib_type = item.get("CollectionType", "unknown")
                    if lib_type in ("tvshows", "movies", "mixed"):
                        libraries.append(
                            EmbyLibrary(
                                id=item.get("Id", ""),
                                name=item.get("Name", ""),
                                type=lib_type,
                                item_count=item.get("ChildCount", 0),
                            )
                        )
                return libraries
            else:
                # 使用 VirtualFolders API（不返回 ChildCount），需要额外获取项目数
                resp = await client.get("/Library/VirtualFolders")
                resp.raise_for_status()
                data = resp.json()

                libraries = []
                items = data if isinstance(data, list) else data.get("Items", data)
                for item in items:
                    lib_type = item.get("CollectionType", "unknown")
                    if lib_type in ("tvshows", "movies", "mixed"):
                        lib_id = item.get("ItemId", "")
                        lib_name = item.get("Name", "")

                        # 获取该媒体库的项目数量
                        item_count = 0
                        if lib_id:
                            try:
                                count_resp = await client.get(
                                    "/Items",
                                    params={
                                        "ParentId": lib_id,
                                        "Recursive": "false",
                                        "Limit": "0",
                                    },
                                )
                                if count_resp.status_code == 200:
                                    count_data = count_resp.json()
                                    item_count = count_data.get("TotalRecordCount", 0)
                            except Exception as e:
                                logger.debug(f"获取媒体库 {lib_name} 项目数失败: {e}")

                        libraries.append(
                            EmbyLibrary(
                                id=lib_id,
                                name=lib_name,
                                type=lib_type,
                                item_count=item_count,
                            )
                        )
                return libraries
        except Exception as e:
            logger.warning(f"获取媒体库列表失败: {e}")
            raise

    async def check_conflict(self, request: ConflictCheckRequest) -> ConflictCheckResult:
        """检查 Emby 中是否存在冲突"""
        config = await self.get_config()

        if not config.enabled or not config.check_before_scrape:
            return ConflictCheckResult(conflict_type=ConflictType.NO_CONFLICT)

        if not config.server_url or not config.api_key:
            return ConflictCheckResult(
                conflict_type=ConflictType.CHECK_FAILED,
                message="Emby 冲突检查已启用，但服务器地址或 API 密钥未配置",
            )

        try:
            async with self._client_session(config) as client:
                # 1. 搜索剧集
                matches = await self._search_series(
                    client, request.series_name, request.tmdb_id, config
                )

                if not matches:
                    return ConflictCheckResult(conflict_type=ConflictType.NO_CONFLICT)

                # 2. 检查集是否存在
                series = matches[0]
                episode = None
                for candidate in matches:
                    episode = await self._check_episode(client, candidate.id, request.season, request.episode)
                    if episode:
                        series = candidate
                        break

                if episode:
                    return ConflictCheckResult(
                        conflict_type=ConflictType.EPISODE_EXISTS,
                        message=f"Emby 中已存在: {series.name} S{request.season:02d}E{request.episode:02d}",
                        existing_series=series,
                        existing_episode=episode,
                    )

                return ConflictCheckResult(
                    conflict_type=ConflictType.SERIES_EXISTS,
                    message=f"Emby 中已存在剧集: {series.name}，但该集不存在",
                    existing_series=series,
                )

        except Exception as e:
            logger.warning(f"Emby 冲突检查失败: {e}")
            return ConflictCheckResult(
                conflict_type=ConflictType.CHECK_FAILED,
                message=f"Emby 冲突检查失败: {str(e)}",
            )

    async def _search_series(
        self,
        client: httpx.AsyncClient,
        name: str,
        tmdb_id: int | None,
        config: EmbyConfig,
    ) -> list[EmbySeriesMatch]:
        """在 Emby 中搜索剧集"""
        params: dict[str, str] = {
            "SearchTerm": name,
            "IncludeItemTypes": "Series",
            "Recursive": "true",
            "Limit": "20",
            "Fields": "ProviderIds,Path",  # 需要获取 ProviderIds
        }

        items: list[dict] = []
        if config.library_ids:
            # Emby only accepts one ParentId per request. Query every selected
            # library explicitly; a global search cannot prove library membership.
            seen_ids: set[str] = set()
            for library_id in dict.fromkeys(config.library_ids):
                library_params = {**params, "ParentId": library_id}
                for item in await self._item_pages(client, library_params):
                    item_id = str(item.get("Id") or "")
                    if item_id and item_id not in seen_ids:
                        seen_ids.add(item_id)
                        items.append(item)
        else:
            items = await self._item_pages(client, params)
        # name is converted to a bounded single-line value.
        logger.info("Emby 搜索 '%s' 找到 %d 个结果", safe_log_value(name), len(items))

        ranked: dict[int, list[EmbySeriesMatch]] = {}
        for item in items:
            provider = item.get("ProviderIds") or {}
            remote_id = provider.get("Tmdb")
            parsed_tmdb_id: int | None = None
            if remote_id not in (None, ""):
                try:
                    parsed_tmdb_id = int(remote_id)
                except (TypeError, ValueError):
                    parsed_tmdb_id = None
            item_name = item.get("Name") or ""
            if tmdb_id and remote_id:
                if str(remote_id) != str(tmdb_id):
                    continue
                rank = 0
            elif item_name.casefold() == name.casefold():
                rank = 1
            elif item_name and (name.casefold() in item_name.casefold() or item_name.casefold() in name.casefold()):
                rank = 2
            else:
                continue
            ranked.setdefault(rank, []).append(EmbySeriesMatch(
                id=item["Id"], name=item_name, year=item.get("ProductionYear"),
                path=item.get("Path"), tmdb_id=parsed_tmdb_id,
            ))
        return ranked[min(ranked)] if ranked else []

    @staticmethod
    async def _item_pages(client, query: dict) -> list[dict]:
        found = []
        pages = 0
        while pages < MAX_EMBY_PAGES and len(found) < MAX_EMBY_ITEMS:
            pages += 1
            page_params = {**query, "StartIndex": str(len(found))} if found else query
            resp = await client.get("/Items", params=page_params)
            resp.raise_for_status()
            page = resp.json()
            entries = page.get("Items", [])
            if not entries:
                break
            if found and len(entries) <= len(found) and entries == found[-len(entries):]:
                raise ValueError("Emby 未推进搜索分页")
            found.extend(entries)
            if len(found) >= page.get("TotalRecordCount", len(found)):
                break
        return found[:MAX_EMBY_ITEMS]


    async def _check_episode(
        self,
        client: httpx.AsyncClient,
        series_id: str,
        season: int,
        episode: int,
    ) -> EmbyEpisodeMatch | None:
        """检查特定集是否存在"""
        params = {
            "ParentId": series_id,
            "IncludeItemTypes": "Episode",
            "Recursive": "true",
            "Fields": "Path",
            "ParentIndexNumber": str(season),
            "IndexNumber": str(episode),
        }
        items = await self._item_pages(client, params)
        # series_id is converted to a bounded single-line value.
        logger.info(
            "Emby 剧集 %s 共有 %d 集",
            safe_log_value(series_id),
            len(items),
        )

        for item in items:
            item_season = item.get("ParentIndexNumber")
            item_episode = item.get("IndexNumber")
            if item_season == season and item_episode == episode:
                # Episode identifiers are converted to bounded single-line values.
                logger.info(
                    "Emby 找到匹配的集: S%sE%s",
                    safe_log_value(f"{season:02d}"),
                    safe_log_value(f"{episode:02d}"),
                )
                return EmbyEpisodeMatch(
                    id=item["Id"],
                    name=item.get("Name") or "",
                    season=season,
                    episode=episode,
                    path=item.get("Path"),
                    series_id=series_id,
                    series_name=item.get("SeriesName", ""),
                )

        # Episode identifiers are converted to bounded single-line values.
        logger.info(
            "Emby 未找到集: S%sE%s",
            safe_log_value(f"{season:02d}"),
            safe_log_value(f"{episode:02d}"),
        )
        return None
