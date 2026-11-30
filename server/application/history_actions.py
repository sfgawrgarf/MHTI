"""历史记录刮削用例 - 重试/冲突处理/重新整理后的刮削执行编排。

从 api/history.py 下沉，路由只做协议转换与校验。
"""

from datetime import date, datetime
import asyncio
import logging
from pathlib import Path

from fastapi import HTTPException

from server.models.history import (
    HistoryRecord,
    HistoryRecordDetail,
    ScrapeLogEntry,
    ScrapeLogStep,
    TaskStatus,
)
from server.infrastructure.file_journal import verified_input
from server.models.scraper import ScrapeByIdRequest
from server.models.tmdb import TMDBEpisode, TMDBSeries, TMDBSeason
from server.application.history_service import HistoryService, build_record_folder_path
from server.application.rescrape_source import RescrapeInput, RescrapeSource
from server.application.scrape_job_service import ScrapeJobService
from server.application.scraped_file_service import ScrapedFileService

logger = logging.getLogger(__name__)

# 存档里保存的是完整图片地址（下载流程用的是 TMDB path），重新整理时需还原
_TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/"


def _to_tmdb_path(url: str | None) -> str | None:
    """把存档的完整图片地址还原成 TMDB path（形如 /abc.jpg）。"""
    if not url or not url.startswith(_TMDB_IMAGE_BASE):
        return None
    rest = url[len(_TMDB_IMAGE_BASE):]
    # 去掉尺寸段（w500 / original / w300 …）
    return rest.split("/", 1)[1] if "/" in rest else None


def _to_date(value: str | None) -> date | None:
    """存档里的日期是字符串，解析失败按无日期处理。"""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def rebuild_metadata(
    record: "HistoryRecordDetail | HistoryRecord",
    *,
    tmdb_id: int,
    season_num: int,
    episode_num: int,
) -> tuple[TMDBSeries, TMDBSeason]:
    """用历史记录里已存的元数据重建 TMDB 模型（重新整理不请求 TMDB）。

    存档里没有整部剧的季列表，所以 seasons 只放当前这一季——季 NFO 因此只能拿到季号，
    这是「不请求 TMDB」这个前提的必然代价。
    """
    episode = TMDBEpisode(
        episode_number=episode_num,
        name=record.episode_title or f"第 {episode_num} 集",
        overview=record.episode_overview,
        air_date=_to_date(record.episode_air_date),
        still_path=_to_tmdb_path(record.episode_still_url),
    )
    season = TMDBSeason(
        season_number=season_num,
        name=f"第 {season_num} 季",
        episodes=[episode],
        episode_count=1,
    )
    series = TMDBSeries(
        id=tmdb_id,
        name=record.title or f"TMDB {tmdb_id}",
        original_name=record.original_title,
        overview=record.plot,
        first_air_date=_to_date(record.release_date),
        vote_average=record.rating,
        poster_path=_to_tmdb_path(record.poster_url),
        genres=list(record.tags or []),
        seasons=[season],
    )
    return series, season


class HistoryScrapeActions:
    """对历史记录执行刮削并回写状态的用例。"""

    def __init__(
        self,
        history_service: HistoryService,
        scrape_job_service: ScrapeJobService,
        scraped_file_service: ScrapedFileService,
        file_service=None,
    ) -> None:
        self._history_service = history_service
        self._scrape_job_service = scrape_job_service
        self._scraped_file_service = scraped_file_service
        # 记录文件清单/清理服务；缺省时重刮只解析输入，不动旧产物
        self._file_service = file_service

    def _resolver(self) -> RescrapeSource:
        """重跑输入解析与旧产物清理（重刮与重新整理共用）。"""
        return RescrapeSource(self._scraped_file_service, self._file_service)

    async def fill_organize_params(self, record, scrape_request) -> None:
        """补齐重跑的输出参数：整理/元数据目录与整理模式。

        conflict_data 只在走过「处理」的记录上有；扫描流程创建的任务（重刮的主要对象）
        把这三个参数存在任务行上。缺了会退化成「原地重命名」——产物落到源文件旁边，
        而不是整理目录，所以重刮必须先补齐。
        """
        if not record.scrape_job_id:
            return
        if (
            scrape_request.output_dir
            and scrape_request.metadata_dir
            and scrape_request.link_mode
        ):
            return

        try:
            job = await self._scrape_job_service.get_job(record.scrape_job_id)
        except Exception as exc:  # noqa: BLE001 - 参数补齐失败就走原有默认值，不阻断重刮
            logger.warning("读取任务参数失败 %s: %s", record.scrape_job_id, exc)
            return
        if job is None:
            return

        scrape_request.output_dir = scrape_request.output_dir or job.output_dir
        scrape_request.metadata_dir = scrape_request.metadata_dir or job.metadata_dir
        scrape_request.link_mode = scrape_request.link_mode or job.link_mode

    async def prepare_input(
        self, record, *, remote: bool = False
    ) -> tuple[RescrapeInput, list[ScrapeLogStep], str]:
        """验证重跑输入，并暂存可恢复的旧产物。

        返回（输入、要追加的日志步骤、登记行该写的源路径）。源文件不可用而改用产物时，
        登记行的 source_path 保持原值（记录的身份是那个源文件），只刷新产物路径。
        """
        resolver = self._resolver()
        input_ = await resolver.prepare(record, remote=remote)
        steps = [ScrapeLogStep(name="准备输入", completed=True, logs=[
            ScrapeLogEntry(message=("改用整理后的产物: " if input_.from_product else "源文件: ") + (input_.staged_from or input_.path)),
        ])]
        if input_.prior_product or input_.staged_from:
            steps.append(ScrapeLogStep(name="保留旧产物", completed=True, logs=[
                ScrapeLogEntry(message="已暂存旧视频，失败时恢复；原有元数据保留至发布。"),
            ]))

        registration_source = "" if input_.from_product else input_.path
        return input_, steps, registration_source

    async def _finalize_prepared(
        self,
        *,
        record_id: str,
        result,
        prepared: RescrapeInput | None,
        manual_job_id: int | None,
        duration_seconds: float,
        registration_source: str | None,
    ) -> dict:
        """收尾：写回状态/登记/路径，并处理让位文件的去留。

        让位文件（上一轮产物的副本）成功后才删，失败则改名回原位——
        磁盘上不能留 .mhti-rescrape 临时文件，也不能把产物弄丢。
        """
        folder_path = None
        if prepared is not None:
            folder_path = build_record_folder_path(
                prepared.staged_from or prepared.path, result.dest_path
            )

        try:
            response = await self._finalize(
                record_id,
                result,
                manual_job_id=manual_job_id,
                duration_seconds=duration_seconds,
                folder_path=folder_path,
                replace_registration=prepared is not None,
                registration_source=registration_source,
                source_signature=prepared.expected_signature if prepared else None,
                fallback_source_path=(prepared.staged_from or prepared.path) if prepared else None,
            )
        except Exception:
            await self._release_input(prepared, dest_path=None, success=False)
            raise

        await self._release_input(prepared, dest_path=result.dest_path, success=result.status.value == "success",
                                  nfo_path=result.nfo_path)
        return response

    async def _release_input(
        self, prepared: RescrapeInput | None, *, dest_path: str | None, success: bool, nfo_path: str | None = None
    ) -> None:
        if prepared is None:
            return
        await self._resolver().release(prepared, dest_path=dest_path, success=success, nfo_path=nfo_path)

    async def restore_locators(self, record: HistoryRecord) -> dict:
        """从关联的 scrape_job 恢复 locator，用于重试/处理时定位 115 等云端文件。

        conflict_data 里没有保存 locator，但 scrape_jobs 表保留了完整的 locator。
        通过 record.scrape_job_id 查表恢复。
        """
        if not record.scrape_job_id:
            return {}
        try:
            job = await self._scrape_job_service.get_job(record.scrape_job_id)
            if job is None:
                return {}
            result = {
                "file_locator": job.file_locator,
                "output_locator": job.output_locator,
                "metadata_locator": job.metadata_locator,
                "allow_local_output": job.allow_local_output,
            }
            # 只保留非空值
            return {k: v for k, v in result.items() if v is not None and v is not False}
        except Exception:
            return {}

    async def queue_scrape_and_update(
        self,
        record_id: str,
        scrape_request,
        user_selection_log: str | None = None,
    ) -> dict:
        """Queue a conflict resolution in the same worker as new scrapes.

        The history row remains the single user-visible record.  The worker
        receives ``continuation_history_id`` and changes that row to running
        when it atomically claims the replacement job, so a request retry
        cannot start a second direct scraper in the API process.
        """
        from server.models.scrape_job import ScrapeJobCreate, ScrapeJobSource

        record = await self._history_service.get_record(record_id)
        if record is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        if record.status == TaskStatus.RUNNING:
            raise HTTPException(status_code=409, detail="该记录正在处理中，请稍后再试")

        old_job = (await self._scrape_job_service.get_job(record.scrape_job_id)
                   if record.scrape_job_id else None)
        correcting = getattr(old_job, "operation", None) == "rematch"
        if correcting:
            scrape_request.file_path = old_job.file_path
            from server.models.organize import OrganizeMode
            scrape_request.link_mode = OrganizeMode.COPY
        locators = await self.restore_locators(record)
        if not correcting:
            # folder_path is a display value ("source => output") after a
            # successful organize or partial publication. Resolve the actual
            # owned input without clearing any competing conflict target.
            input_ = await self._resolver().resolve(record, remote=bool(locators.get("file_locator")))
            scrape_request.file_path = input_.path
        output_dir = scrape_request.output_dir or str(Path(scrape_request.file_path).parent)
        job = await self._scrape_job_service.create_job(
            ScrapeJobCreate(
                file_path=scrape_request.file_path,
                output_dir=output_dir,
                metadata_dir=scrape_request.metadata_dir,
                file_locator=getattr(scrape_request, "file_locator", None)
                or locators.get("file_locator"),
                output_locator=getattr(scrape_request, "output_locator", None)
                or locators.get("output_locator"),
                metadata_locator=getattr(scrape_request, "metadata_locator", None)
                or locators.get("metadata_locator"),
                allow_local_output=getattr(scrape_request, "allow_local_output", False)
                or bool(locators.get("allow_local_output")),
                link_mode=scrape_request.link_mode,
                source=ScrapeJobSource.MANUAL,
                source_id=record.manual_job_id,
                advanced_settings=(getattr(scrape_request, "advanced_settings", None)
                                   or getattr(old_job, "advanced_settings", None)),
                replaces_job_id=old_job.replaces_job_id if correcting else record.scrape_job_id,
                operation="rematch" if correcting else "scrape",
                correction_history_id=old_job.correction_history_id if correcting else None,
                continuation_history_id=record.id,
                correction_tmdb_id=scrape_request.tmdb_id,
                correction_season=scrape_request.season,
                correction_episode=scrape_request.episode,
                file_action=getattr(scrape_request, "file_action", None),
                selection_log=user_selection_log,
                skip_emby_check=getattr(scrape_request, "skip_emby_check", False),
            ),
            skip_duplicate_check=True,
        )
        if job is None:
            raise HTTPException(status_code=409, detail="该记录或文件已在处理中，请勿重复提交")

        if record.scrape_job_id:
            from server.models.scrape_job import ScrapeJobStatus

            await self._scrape_job_service.update_job(
                record.scrape_job_id,
                status=ScrapeJobStatus.REPLACED,
                finished_at=datetime.now(),
                replaced_by_job_id=job.id,
            )
        return {
            "success": True,
            "queued": True,
            "job_id": job.id,
            "message": "已加入刮削队列，请在记录页查看结果",
        }

    async def skip_record(self, record_id: str, message: str = "用户跳过") -> dict:
        """Close both sides of a user skip decision."""
        from server.models.scrape_job import ScrapeJobStatus

        record = await self._history_service.get_record(record_id)
        if record is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        await self._history_service.update_record(
            record_id,
            status=TaskStatus.SKIPPED,
            error_message=message,
        )
        if record.scrape_job_id:
            job = await self._scrape_job_service.get_job(record.scrape_job_id)
            if job is not None and job.status in {
                ScrapeJobStatus.PENDING,
                ScrapeJobStatus.RUNNING,
                ScrapeJobStatus.PENDING_ACTION,
            }:
                await self._scrape_job_service.update_job(
                    job.id,
                    status=ScrapeJobStatus.SKIPPED,
                    finished_at=datetime.now(),
                    error_message=message,
                )
        if record.manual_job_id:
            from server.application.manual_job_service import ManualJobService

            await ManualJobService(db_path=self._history_service.db_path).refresh_progress(record.manual_job_id)
        return {"success": True, "message": "已跳过"}

    async def queue_record_operation(
        self, record_id: str, scrape_request=None, *, operation: str = "retry",
        selection_log: str | None = None,
    ) -> dict:
        """Reserve the history row and persist work before any file mutation."""
        from server.models.scrape_job import ScrapeJobCreate, ScrapeJobSource

        record = await self._history_service.get_record(record_id)
        if record is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        if record.status == TaskStatus.RUNNING:
            raise HTTPException(status_code=409, detail="该记录已在处理或排队中")
        old_job = (
            await self._scrape_job_service.get_job(record.scrape_job_id)
            if record.scrape_job_id else None
        )
        correcting = getattr(old_job, "operation", None) == "rematch"
        locators = await self.restore_locators(record)
        if correcting:
            input_path = old_job.file_path
        else:
            input_ = await self._resolver().resolve(record, remote=bool(locators.get("file_locator")))
            input_path = input_.path
        if scrape_request is None:
            files = await self._scraped_file_service.list_by_history_record(record_id)
            tmdb_id = record.tmdb_id or next((item.tmdb_id for item in files if item.tmdb_id), None)
            tmdb_id = tmdb_id or (record.conflict_data or {}).get("tmdb_id")
            if not tmdb_id or not record.title or record.season_number is None or record.episode_number is None:
                raise HTTPException(status_code=400, detail="记录缺少已存的标题或季集信息，请改用按 TMDB ID 重刮")
            scrape_request = ScrapeByIdRequest(
                file_path=input_path,
                tmdb_id=tmdb_id,
                season=record.season_number,
                episode=record.episode_number,
                output_dir=getattr(old_job, "output_dir", None),
                metadata_dir=getattr(old_job, "metadata_dir", None),
                link_mode=getattr(old_job, "link_mode", None),
                **locators,
            )
        await self.fill_organize_params(record, scrape_request)
        if correcting:
            from server.models.organize import OrganizeMode
            scrape_request.link_mode = OrganizeMode.COPY
        job = await self._scrape_job_service.create_job(
            ScrapeJobCreate(
                file_path=input_path,
                output_dir=scrape_request.output_dir or str(Path(input_path).parent),
                metadata_dir=scrape_request.metadata_dir,
                link_mode=scrape_request.link_mode,
                file_locator=locators.get("file_locator"),
                output_locator=locators.get("output_locator"),
                metadata_locator=locators.get("metadata_locator"),
                allow_local_output=bool(locators.get("allow_local_output")),
                advanced_settings=scrape_request.advanced_settings or getattr(old_job, "advanced_settings", None),
                source=ScrapeJobSource.MANUAL,
                source_id=record.manual_job_id,
                replaces_job_id=old_job.replaces_job_id if correcting else record.scrape_job_id,
                correction_history_id=old_job.correction_history_id if correcting else None,
                continuation_history_id=record_id,
                correction_tmdb_id=scrape_request.tmdb_id,
                correction_season=scrape_request.season,
                correction_episode=scrape_request.episode,
                operation="rematch" if correcting else operation,
                selection_log=selection_log,
                skip_emby_check=scrape_request.skip_emby_check,
                file_action=scrape_request.file_action,
            ),
            skip_duplicate_check=True,
        )
        if job is None:
            raise HTTPException(status_code=409, detail="该记录或文件已在处理中，请勿重复提交")
        if correcting and record.scrape_job_id:
            from server.models.scrape_job import ScrapeJobStatus

            await self._scrape_job_service.update_job(
                record.scrape_job_id,
                status=ScrapeJobStatus.REPLACED,
                finished_at=datetime.now(),
                replaced_by_job_id=job.id,
            )
        return {"success": True, "queued": True, "job_id": job.id, "message": "已加入队列，请在记录页查看结果"}

    async def execute_scrape_and_update(
        self,
        record_id: str,
        scrape_request,
        user_selection_log: str | None = None,
        *,
        resolve_input: bool = False,
    ) -> dict:
        """执行刮削并更新记录状态（公共逻辑）。

        resolve_input=True 是「重刮」入口：记录里的 folder_path 是 `源文件 => 产物`
        一整串，直接拿去当 file_path 必然报文件不存在，所以先按「源文件优先、没有源文件
        就用产物」解析出真实输入，并清掉上一轮旧产物（否则整理步骤会报目标文件已存在）。
        冲突处理分支不传这个参数：那里的产物属于别的记录，删不得。
        """
        from server.bootstrap import get_scraper_service

        history_service = self._history_service
        scraper = get_scraper_service()

        # 获取原有日志和 manual_job_id
        record = await history_service.get_record(record_id)
        existing_logs = list(record.scrape_logs) if record and record.scrape_logs else []
        manual_job_id = record.manual_job_id if record else None

        # 解析输入并发日志（在落 running 之前）：源文件与产物都没了要直接报 400，
        # 不能先把状态改成运行中再失败
        prepared: RescrapeInput | None = None
        registration_source: str | None = None
        try:
            if resolve_input and record is not None:
                remote = bool(getattr(scrape_request, "file_locator", None))
                await self.fill_organize_params(record, scrape_request)
                prepared, prepared_steps, registration_source = await self.prepare_input(record, remote=remote)
                scrape_request.file_path = prepared.path
                existing_logs.extend(prepared_steps)
                await history_service.update_scrape_logs(record_id, existing_logs)

            # 如果有用户选择日志，添加到原有日志后
            if user_selection_log:
                user_log = ScrapeLogStep(
                    name="用户手动选择",
                    completed=True,
                    logs=[ScrapeLogEntry(message=user_selection_log)],
                )
                existing_logs.append(user_log)
                await history_service.update_scrape_logs(record_id, existing_logs)

            # 创建日志回调
            async def on_log_update(logs):
                # 将新日志追加到原有日志后
                combined_logs = existing_logs + logs
                await history_service.update_scrape_logs(record_id, combined_logs)

            # 先落 running：列表与详情页据此实时显示「正在处理」——重刮/处理都要跑几十秒；
            # started_at 取当下（记录可能创建于几天前，executed_at 不能当本次开始时间用）
            run_started_at = datetime.now()
            await history_service.update_record(
                record_id,
                status=TaskStatus.RUNNING,
                error_message="",
                started_at=run_started_at,
                # 记下本次使用的匹配：用户换过 ID/季/集时记录跟着更新，
                # 下次重试的预填不会又拿出旧 ID
                tmdb_id=scrape_request.tmdb_id,
                season_number=scrape_request.season,
                episode_number=scrape_request.episode,
            )

            try:
                with verified_input(prepared.path if prepared else None, prepared.expected_signature if prepared else None):
                    result = await scraper.scrape_by_id(scrape_request, on_log_update=on_log_update)
            except (asyncio.CancelledError, HTTPException):
                raise
            except Exception as exc:
                # 任何未预期的异常都要落 failed，否则记录会永远停在 running，
                # 而 running 状态在本服务里是禁止再加工的
                await history_service.update_record(
                    record_id,
                    status=TaskStatus.FAILED,
                    error_message=str(exc),
                    duration_seconds=(datetime.now() - run_started_at).total_seconds(),
                )
                raise

            return await self._finalize_prepared(
                record_id=record_id,
                result=result,
                prepared=prepared,
                manual_job_id=manual_job_id,
                duration_seconds=(datetime.now() - run_started_at).total_seconds(),
                registration_source=registration_source,
            )
        except BaseException:
            await self._release_input(prepared, dest_path=None, success=False)
            raise

    async def reorganize_from_metadata(self, record_id: str, *, claimed: bool = False) -> dict:
        """用已存元数据重跑整理（命名/移动/NFO/图片），全程不请求 TMDB。

        与重刮的分工：重新整理用于「配置改了、目标被删了、上次整理结果不对」；
        要拿 TMDB 的最新元数据则应该走重刮。
        """
        from server.bootstrap import get_scraper_service

        history_service = self._history_service

        record = await history_service.get_record(record_id)
        if record is None:
            raise HTTPException(status_code=404, detail="记录不存在")

        if record.status == TaskStatus.RUNNING and not claimed:
            raise HTTPException(status_code=400, detail="该记录正在处理中，请稍后再试")

        season_num = record.season_number
        episode_num = record.episode_number
        if not record.title or season_num is None or episode_num is None:
            raise HTTPException(
                status_code=400,
                detail="记录缺少已存的标题或季集信息，请改用「按 TMDB ID 重刮」",
            )

        # 源文件路径与 TMDB ID 都取自登记表，缺失时退回记录自身
        files = await self._scraped_file_service.list_by_history_record(record_id)
        tmdb_id = record.tmdb_id or next((item.tmdb_id for item in files if item.tmdb_id), None)
        if tmdb_id is None and record.conflict_data:
            tmdb_id = record.conflict_data.get("tmdb_id")
        if tmdb_id is None:
            raise HTTPException(
                status_code=400,
                detail="记录缺少 TMDB ID，请改用「按 TMDB ID 重刮」",
            )

        locators = await self.restore_locators(record)
        # 输入与重刮同一套规则：源文件优先、源文件没了就用产物（顺带清旧产物，
        # 否则整理步骤会撞上「目标文件已存在」）
        prepared = None
        try:
            prepared, prepared_steps, registration_source = await self.prepare_input(
                record, remote=bool(locators.get("file_locator"))
            )

            series, season_info = rebuild_metadata(
                record, tmdb_id=tmdb_id, season_num=season_num, episode_num=episode_num
            )

            conflict_data = record.conflict_data or {}
            link_mode_value = conflict_data.get("link_mode")
            from server.models.organize import OrganizeMode

            scrape_request = ScrapeByIdRequest(
                file_path=prepared.path,
                tmdb_id=tmdb_id,
                season=season_num,
                episode=episode_num,
                output_dir=conflict_data.get("output_dir"),
                metadata_dir=conflict_data.get("metadata_dir"),
                link_mode=OrganizeMode(link_mode_value) if link_mode_value else None,
                **locators,
            )
            # 重新整理同样要补齐输出目录：缺了会改成「原地重命名」
            await self.fill_organize_params(record, scrape_request)

            existing_logs = list(record.scrape_logs or [])
            existing_logs.extend(prepared_steps)
            user_log = ScrapeLogStep(
                name="重新整理",
                completed=True,
                logs=[ScrapeLogEntry(message="用户触发重新整理（使用已存元数据）")],
            )
            existing_logs.append(user_log)
            await history_service.update_scrape_logs(record_id, existing_logs)

            # 先落 running 状态：列表与详情页据此实时显示「正在重新整理」
            run_started_at = datetime.now()
            await history_service.update_record(
                record_id,
                status=TaskStatus.RUNNING,
                error_message="",
                started_at=run_started_at,
            )

            async def on_log_update(logs):
                await history_service.update_scrape_logs(record_id, existing_logs + logs)

            scraper = get_scraper_service()
            with verified_input(prepared.path, prepared.expected_signature):
                result = await scraper.reorganize_with_metadata(
                    scrape_request,
                    series=series,
                    season_info=season_info,
                    on_log_update=on_log_update,
                )

            return await self._finalize_prepared(
                record_id=record_id,
                result=result,
                prepared=prepared,
                manual_job_id=record.manual_job_id,
                duration_seconds=(datetime.now() - run_started_at).total_seconds(),
                registration_source=registration_source,
            )
        except BaseException:
            await self._release_input(prepared, dest_path=None, success=False)
            raise

    async def _finalize(
        self,
        record_id: str,
        result,
        *,
        manual_job_id: int | None,
        duration_seconds: float,
        folder_path: str | None = None,
        replace_registration: bool = False,
        registration_source: str | None = None,
        source_signature: dict | None = None,
        fallback_source_path: str | None = None,
    ) -> dict:
        """刮削与重新整理共用的收尾：写回状态与元数据、维护手动任务计数。

        两个入口共用同一段落，避免「重刮成功但重新整理漏更字段」这类悄悄漂移。
        folder_path 只在重跑（重刮/重新整理）时传入，写成本次实际的「输入 => 产物」；
        replace_registration 让登记就地更新原行，不因路径变化多出一条。
        """
        history_service = self._history_service
        history_service.clear_log_cache(record_id)

        if result.status.value == "success":
            series = result.series_info
            episode = result.episode_info
            await history_service.update_record(
                record_id,
                status=TaskStatus.SUCCESS,
                # 空串而不是 None：update_fields 把 None 解释成「字段不修改」，
                # 传 None 会让上一次失败的错误信息挂在「成功」记录上
                error_message="",
                title=series.name if series else None,
                original_title=series.original_name if series else None,
                plot=series.overview if series else None,
                poster_url=f"https://image.tmdb.org/t/p/w500{series.poster_path}" if series and series.poster_path else None,
                release_date=str(series.first_air_date) if series and series.first_air_date else None,
                rating=series.vote_average if series else None,
                tags=series.genres if series else None,
                season_number=result.parsed_season,
                episode_number=result.parsed_episode,
                episode_title=episode.name if episode else None,
                episode_overview=episode.overview if episode else None,
                episode_still_url=f"https://image.tmdb.org/t/p/w500{episode.still_path}" if episode and episode.still_path else None,
                episode_air_date=str(episode.air_date) if episode and episode.air_date else None,
                # 重刮/重新整理也要写回真实耗时（此前后端只在任务流里写，重刮记录永远是旧值）
                duration_seconds=duration_seconds,
                folder_path=folder_path,
            )

            # 登记产物：scraped_files 是记录详情「删除文件」与「重新整理」定位源文件/产物的依据
            # （设置页的「已刮削文件」面板已于 2026-09-27 移除，登记本身仍是必要的）。
            # 登记失败不影响刮削结果本身，故单独兜住异常。
            try:
                await self._scraped_file_service.register_output(
                    history_record_id=record_id,
                    # 重跑时用调用方给的源路径（产物作为输入时为空，保留登记行原有源文件）
                    source_path=(
                        registration_source if registration_source is not None else result.file_path
                    ),
                    fallback_source_path=fallback_source_path or result.file_path,
                    target_path=result.dest_path, target_signature=result._target_signature,
                    tmdb_id=result.selected_id,
                    season=result.parsed_season,
                    episode=result.parsed_episode,
                    title=series.name if series else None,
                    replace_existing=replace_registration,
                    source_signature=source_signature,
                )
            except Exception as exc:  # noqa: BLE001 - 登记是附带动作，不能拖垮刮削结果
                logger.warning(f"登记刮削产物失败 {record_id}: {exc}")

            # Recompute from persisted outcomes; repeated retries must be idempotent.
            if manual_job_id:
                from server.application.manual_job_service import ManualJobService

                job_service = ManualJobService(db_path=history_service.db_path)
                await job_service.refresh_progress(manual_job_id)

            return {"success": True, "message": "处理成功", "dest_path": result.dest_path}

        from server.models.history import HistoryConflictType
        actionable = {item.value: item for item in HistoryConflictType}
        if result.status.value in actionable:
            record = await history_service.get_record(record_id)
            job = await self._scrape_job_service.get_job(record.scrape_job_id) if record and record.scrape_job_id else None
            conflict_data = {
                "output_dir": getattr(job, "output_dir", None),
                "metadata_dir": getattr(job, "metadata_dir", None),
                "link_mode": job.link_mode.value if job and job.link_mode else None,
                "tmdb_id": result.selected_id,
                "season": result.parsed_season, "episode": result.parsed_episode,
                "parsed_title": result.parsed_title,
                "parsed_season": result.parsed_season, "parsed_episode": result.parsed_episode,
                "dest_path": result.dest_path,
                "series_info": result.series_info.model_dump(mode="json") if result.series_info else None,
                "search_results": [item.model_dump(mode="json") for item in result.search_results or []],
                "emby_message": result.message,
                "emby_conflict": result.emby_conflict.model_dump(mode="json") if result.emby_conflict else None,
            }
            await history_service.update_record(
                record_id, status=TaskStatus.PENDING_ACTION,
                error_message=result.message, duration_seconds=duration_seconds,
                conflict_type=actionable[result.status.value], conflict_data=conflict_data,
            )
            return {"success": False, "status": "pending_action", "conflict_type": result.status.value,
                    "conflict_data": conflict_data, "message": result.message}

        await history_service.update_record(
            record_id,
            status=TaskStatus.FAILED,
            error_message=result.message,
            duration_seconds=duration_seconds,
        )
        raise HTTPException(status_code=400, detail=result.message)
