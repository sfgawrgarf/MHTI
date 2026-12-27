"""Regression tests for MHTI v2.2.0 full audit remediations (B1-B18, O1-O10)."""

from __future__ import annotations

from datetime import datetime
import json
import logging
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import httpx
import pytest

from server.application.ai_provider_service import AIProviderService
from server.application.file_recovery import reconcile_file_operations
from server.application.history_files import HistoryFileService
from server.application.history_service import HistoryService
from server.application.library import FolderScanUseCase
from server.application.manual_job_service import ManualJobService
from server.application.scheduler_service import SchedulerService
from server.application.scrape_job_service import ScrapeJobService
from server.application.scraped_file_service import ScrapedFileService
from server.application.scraping.output_transaction import _resolve_rename_collision
from server.application.scraping.service import ScraperService
from server.common.exceptions import AppException, ErrorCode
from server.common.path_security import PathSecurityError
from server.domain.artifacts.image_service import ImageService
from server.domain.artifacts.nfo_service import NFOService
from server.domain.artifacts.rename_service import RenameService
from server.domain.system.template_service import TemplateService
from server.domain.parsing.parser_service import ParserService
from server.domain.parsing.parsers.base import ParseContext
from server.domain.parsing.parsers.cleaner import CleanerPlugin
from server.domain.system.config_service import ConfigService
from server.infrastructure import file_journal
from server.infrastructure.db import create_all_tables
from server.infrastructure.log_configuration import LoggingRuntime
from server.infrastructure.log_handler import DatabaseLogHandler
from server.models.ai import AIConfig, AIRecognitionResult
from server.models.config import ProxyConfig, ProxyType
from server.models.emby import ConflictCheckResult, ConflictType, EmbyConfig
from server.models.file import ScannedFile
from server.models.history import (
    HistoryConflictType,
    HistoryFileRole,
    HistoryRecordCreate,
    TaskSource,
    TaskStatus,
)
from server.models.log import LogConfig, LogLevel
from server.models.manual_job import ManualJobCreate, ManualJobStatus
from server.models.organize import OrganizeConfig
from server.models.scheduler import ScheduledTaskCreate
from server.models.scrape_job import ScrapeJobCreate, ScrapeJobSource, ScrapeJobStatus
from server.models.scraper import ScrapeByIdRequest, ScrapeRequest, ScrapeStatus
from server.models.storage import StorageLocator, StorageProvider
from server.models.tmdb import TMDBEpisode, TMDBSearchResponse, TMDBSearchResult, TMDBSeason, TMDBSeries


async def init_db(db_path: Path) -> None:
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()


def _sample_series(tmdb_id: int = 1001, name: str = "Test OVA") -> TMDBSeries:
    return TMDBSeries(
        id=tmdb_id,
        name=name,
        original_name=name,
        seasons=[TMDBSeason(season_number=1, name="Season 1", episode_count=2)],
    )


def _sample_season(season_number: int = 1) -> TMDBSeason:
    return TMDBSeason(
        season_number=season_number,
        name=f"Season {season_number}",
        episode_count=2,
        episodes=[
            TMDBEpisode(episode_number=1, name="Ep 1"),
            TMDBEpisode(episode_number=2, name="Ep 2"),
        ],
    )


def _make_emby_conflict_mock(message: str = "Emby 中已存在: Test OVA S01E01") -> MagicMock:
    emby = MagicMock()
    emby.get_config = AsyncMock(
        return_value=EmbyConfig(
            enabled=True,
            check_before_scrape=True,
            server_url="http://emby.local:8096",
            api_key="test-key",
        )
    )
    emby.check_conflict = AsyncMock(
        return_value=ConflictCheckResult(
            conflict_type=ConflictType.EPISODE_EXISTS,
            message=message,
        )
    )
    return emby


def _make_scraper(
    temp_db: Path,
    tmdb,
    *,
    emby=None,
    ai_provider_service=None,
    media_alias_service=None,
) -> ScraperService:
    scraper = ScraperService(
        config_service=ConfigService(db_path=temp_db),
        tmdb_service=tmdb,
        parser_service=ParserService(),
        nfo_service=NFOService(),
        rename_service=RenameService(template_service=TemplateService(db_path=temp_db)),
        image_service=None,
        subtitle_service=None,
        emby_service=emby,
    )
    if ai_provider_service is not None:
        scraper.ai_provider = ai_provider_service
    if media_alias_service is not None:
        scraper.media_alias_service = media_alias_service
    return scraper


@pytest.mark.asyncio
async def test_b1_scrape_by_id_runs_emby_conflict_check(temp_db: Path, tmp_path: Path):
    await init_db(temp_db)
    tmdb = MagicMock()
    tmdb.get_series_by_api = AsyncMock(return_value=_sample_series())
    tmdb.get_season_by_api = AsyncMock(return_value=_sample_season())

    emby = _make_emby_conflict_mock()

    scraper = _make_scraper(temp_db, tmdb, emby=emby)
    media = tmp_path / "show.mkv"
    media.write_bytes(b"video")

    res = await scraper.scrape_by_id(
        ScrapeByIdRequest(
            file_path=str(media),
            tmdb_id=1001,
            season=1,
            episode=1,
            output_dir=str(tmp_path / "out"),
            skip_emby_check=False,
        )
    )
    assert res.status == ScrapeStatus.EMBY_CONFLICT
    assert res.emby_conflict is not None
    assert res.emby_conflict.conflict_type == ConflictType.EPISODE_EXISTS
    assert emby.check_conflict.await_count == 1


@pytest.mark.asyncio
async def test_b2_ai_provider_uses_proxy_and_scraper_applies_episode_and_fallback_titles(
    temp_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    await init_db(temp_db)
    config_service = ConfigService(db_path=temp_db)
    await config_service.save_proxy_config(
        ProxyConfig(type=ProxyType.HTTP, host="127.0.0.1", port=7890)
    )
    ai_provider = AIProviderService(config_service)
    await ai_provider.save_config(
        AIConfig(enabled=True, model="gpt-test", api_key="secret", base_url="https://ai.example/v1")
    )

    captured_proxy: list[str | None] = []

    class FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "choices": [
                    {
                        "message": {
                            "content": '{"title":"Alt Title","search_titles":["Miss","Hit"],"season":1,"episode":2,"selected_candidate_id":null,"confidence":0.95,"needs_confirmation":false}'
                        }
                    }
                ]
            }

    class CapturingClient:
        def __init__(self, *args, **kwargs):
            captured_proxy.append(kwargs.get("proxy"))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            return FakeResp()

    import server.application.ai_provider_service as ai_mod

    monkeypatch.setattr(ai_mod.httpx, "AsyncClient", CapturingClient)
    ai_res = await ai_provider.recognize(file_path="/media/unknown.mkv", evidence={}, candidates=[])
    assert captured_proxy == ["http://127.0.0.1:7890"]
    assert ai_res.search_titles == ["Miss", "Hit"]
    assert ai_res.episode == 2

    # Verify ScraperService iterates search_titles[1:] and applies AI episode when rule parser missed it
    tmdb = MagicMock()
    searched_queries: list[str] = []

    async def fake_search(query: str, language: str | None = None):
        searched_queries.append(query)
        if query == "Hit":
            item = TMDBSearchResult(id=1001, name="Hit", adult=True)
            return TMDBSearchResponse(query=query, total_results=1, results=[item])
        return TMDBSearchResponse(query=query, total_results=0, results=[])

    tmdb.search_series_by_api = AsyncMock(side_effect=fake_search)
    tmdb.get_series_by_api = AsyncMock(return_value=_sample_series(1001, "Hit"))
    tmdb.get_season_by_api = AsyncMock(return_value=_sample_season(1))

    ai_mock = MagicMock()
    ai_mock.get_config = AsyncMock(return_value=AIConfig(enabled=True, model="m", api_key="k"))
    ai_mock.recognize = AsyncMock(
        return_value=AIRecognitionResult(
            title="Hit",
            search_titles=["Miss", "Hit"],
            season=1,
            episode=2,
            confidence=0.95,
            needs_confirmation=False,
        )
    )

    emby = MagicMock()
    emby.check_conflict = AsyncMock(
        return_value=ConflictCheckResult(conflict_type=ConflictType.EPISODE_EXISTS, message="stop here")
    )

    scraper = _make_scraper(temp_db, tmdb, emby=emby, ai_provider_service=ai_mock)
    media = tmp_path / "ObscureSpecialName.mkv"
    media.write_bytes(b"video")
    result = await scraper.scrape_file(
        ScrapeRequest(file_path=str(media), output_dir=str(tmp_path / "out"))
    )
    assert "Hit" in searched_queries
    assert result.selected_id == 1001
    assert result.parsed_season == 1
    assert result.parsed_episode == 2
    assert result.status == ScrapeStatus.EMBY_CONFLICT


@pytest.mark.asyncio
async def test_b3_115_watcher_and_scan_deduplication(temp_db: Path):
    await init_db(temp_db)
    history = HistoryService(db_path=temp_db)
    jobs = ScrapeJobService(db_path=temp_db)
    scraped = ScrapedFileService(db_path=temp_db)

    locator = StorageLocator(
        provider=StorageProvider.P115,
        path="/115网盘/Inbox/Show Ep01.mkv",
        file_id="fid-100",
        parent_id="pid-1",
        is_dir=False,
    )
    out_locator = StorageLocator(
        provider=StorageProvider.P115,
        path="/115网盘/Library",
        file_id="pid-out",
        is_dir=True,
    )
    # Seed a completed 115 scrape job + history + scraped_files row
    seed_job_id = "seedjob115"
    await jobs._repo.insert_job(
        seed_job_id,
        ScrapeJobCreate(
            file_path=locator.path,
            output_dir=out_locator.path,
            file_locator=locator,
            output_locator=out_locator,
            source=ScrapeJobSource.WATCHER,
        ),
        created_at="2026-01-01T00:00:00",
        advanced_settings_json=None,
        file_locator_json=locator.model_dump_json(),
        output_locator_json=out_locator.model_dump_json(),
        metadata_locator_json=None,
    )
    await jobs.update_job(seed_job_id, status=ScrapeJobStatus.SUCCESS)
    rec = await history.create_record(
        HistoryRecordCreate(
            task_name="seed",
            folder_path=f"{locator.path} => /115网盘/Library/Show/S01E01.mkv",
            status=TaskStatus.SUCCESS,
            source=TaskSource.WATCHER,
            total_files=1,
            success_count=1,
            failed_count=0,
            duration_seconds=0.1,
            scrape_job_id=seed_job_id,
        )
    )
    assert len(rec.id) == 32  # B8 full UUID hex
    await scraped.register_output(
        history_record_id=rec.id,
        source_path=locator.path,
        target_path="/115网盘/Library/Show/S01E01.mkv",
        tmdb_id=1001,
        season=1,
        episode=1,
        title="Show",
    )

    # Watcher restart tries to enqueue the same 115 file_id -> skipped!
    dup = await jobs.create_job(
        ScrapeJobCreate(
            file_path=locator.path,
            output_dir=out_locator.path,
            file_locator=locator,
            output_locator=out_locator,
            source=ScrapeJobSource.WATCHER,
        )
    )
    assert dup is None

    # A replaced file at the same path with a NEW file_id is NOT skipped!
    new_locator = locator.model_copy(update={"file_id": "fid-200"})
    fresh = await jobs.create_job(
        ScrapeJobCreate(
            file_path=new_locator.path,
            output_dir=out_locator.path,
            file_locator=new_locator,
            output_locator=out_locator,
            source=ScrapeJobSource.WATCHER,
        )
    )
    assert fresh is not None
    assert len(fresh.id) == 32  # B8

    # FolderScanUseCase excludes already-scraped 115 file when exclude_scraped=True
    file_service = MagicMock()
    file_service.scan_folder_async = AsyncMock(
        return_value=[
            ScannedFile(filename="Show Ep01.mkv", path=locator.path, size=100, extension=".mkv", file_id="fid-100"),
            ScannedFile(filename="Show Ep02.mkv", path="/115网盘/Inbox/Show Ep02.mkv", size=100, extension=".mkv", file_id="fid-201"),
        ]
    )
    use_case = FolderScanUseCase(file_service, history)
    scan_locator = StorageLocator(provider=StorageProvider.P115, path="/115网盘/Inbox", file_id="pid-1", is_dir=True)
    _, remaining, excluded = await use_case.scan("/115网盘/Inbox", scan_locator, exclude_scraped=True)
    assert excluded == 1
    assert [f.file_id for f in remaining] == ["fid-201"]


@pytest.mark.asyncio
async def test_b5_history_files_symlink_root_dangling_symlink_and_subtitles(
    temp_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    await init_db(temp_db)
    real_root = tmp_path / "real_media"
    real_root.mkdir()
    link_root = tmp_path / "media_link"
    os.symlink(real_root, link_root)
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(link_root))

    show_dir = link_root / "Show"
    season_dir = show_dir / "Season 1"
    season_dir.mkdir(parents=True)

    # Dangling symlink as episode video + NFO + subtitle + shared season/show metadata
    video_link = season_dir / "Show - S01E01.mkv"
    os.symlink(tmp_path / "missing_source.mkv", video_link)
    nfo = season_dir / "Show - S01E01.nfo"
    nfo.write_text("<episodedetails/>", encoding="utf-8")
    sub = season_dir / "Show - S01E01.zh.srt"
    sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n", encoding="utf-8")
    season_nfo = season_dir / "season.nfo"
    season_nfo.write_text("<season/>", encoding="utf-8")
    show_nfo = show_dir / "tvshow.nfo"
    show_nfo.write_text("<tvshow/>", encoding="utf-8")

    history = HistoryService(db_path=temp_db)
    scraped = ScrapedFileService(db_path=temp_db)
    config = ConfigService(db_path=temp_db)
    await config.save_organize_config(OrganizeConfig(organize_dir=str(link_root)))
    jobs = ScrapeJobService(db_path=temp_db)
    rec = await history.create_record(
        HistoryRecordCreate(
            task_name="t",
            folder_path=str(video_link),
            status=TaskStatus.SUCCESS,
            total_files=1,
            success_count=1,
            failed_count=0,
            duration_seconds=0.1,
        )
    )
    await scraped.register_output(
        history_record_id=rec.id,
        source_path=str(tmp_path / "missing_source.mkv"),
        target_path=str(video_link),
        tmdb_id=1001,
        season=1,
        episode=1,
        title="Show",
    )

    hfs = HistoryFileService(history, scraped, config, jobs)
    listed = await hfs.list_files(rec.id, include_shared_metadata=True)
    organized_entry = next((f for f in listed.files if f.role == HistoryFileRole.ORGANIZED), None)
    assert organized_entry is not None
    assert organized_entry.exists is True
    assert organized_entry.deletable is True
    meta_paths = {Path(item.path).name for item in listed.files if item.role == HistoryFileRole.METADATA}
    assert "Show - S01E01.zh.srt" in meta_paths
    assert "season.nfo" in meta_paths
    assert "tvshow.nfo" in meta_paths

    delete_res = await hfs.delete_files(rec.id, scope="organized")
    assert delete_res.failed == 0
    assert not video_link.is_symlink()
    assert not sub.exists()
    assert not season_nfo.exists()
    assert not show_nfo.exists()


@pytest.mark.asyncio
async def test_b6_b7_b14_exceptions_logging_and_drain():
    exc = AppException(code=ErrorCode.INVALID_PATH, message="目录无效", status_code=400)
    payload = exc.to_dict()
    assert payload["detail"] == "目录无效"
    assert payload["error"]["message"] == "目录无效"

    root_logger = logging.getLogger("test.b7.root")
    db_handler = DatabaseLogHandler(MagicMock())
    db_handler.setLevel(logging.WARNING)
    runtime = LoggingRuntime(root_logger, None, db_handler)
    runtime.apply(LogConfig(log_level=LogLevel.INFO, console_enabled=False, file_enabled=False, db_enabled=True))
    # B7: INFO global level must NOT lower database_handler below WARNING
    assert db_handler.level == logging.WARNING

    runtime.apply(LogConfig(log_level=LogLevel.ERROR, console_enabled=False, file_enabled=False, db_enabled=True))
    assert db_handler.level == logging.ERROR

    # B14: drain() closes handler so subsequent emit() cannot restart _flush_task
    await db_handler.drain()
    assert db_handler._closed is True
    db_handler.emit(logging.LogRecord("x", logging.ERROR, __file__, 1, "after drain", (), None))
    assert db_handler._flush_task is None
    assert db_handler._started is False


@pytest.mark.asyncio
async def test_b9_b17_o1_history_conflict_filter_like_escape_chunking_and_bom(temp_db: Path):
    await init_db(temp_db)
    history = HistoryService(db_path=temp_db)

    # Create 2 NO_MATCH records, then 3 newer NEED_SELECTION records
    for i in range(2):
        rec = await history.create_record(
            HistoryRecordCreate(
                task_name=f"nomatch_{i}",
                folder_path=f"/media/nm_{i}.mkv",
                status=TaskStatus.PENDING_ACTION,
                total_files=1,
                success_count=0,
                failed_count=0,
                duration_seconds=0.1,
            )
        )
        await history.update_record(rec.id, conflict_type=HistoryConflictType.NO_MATCH)
    for i in range(3):
        rec = await history.create_record(
            HistoryRecordCreate(
                task_name=f"select_100%_{i}",
                folder_path=f"/media/sel_{i}.mkv",
                status=TaskStatus.PENDING_ACTION,
                total_files=1,
                success_count=0,
                failed_count=0,
                duration_seconds=0.1,
            )
        )
        await history.update_record(rec.id, conflict_type=HistoryConflictType.NEED_SELECTION)

    # B9: SQL filter finds NO_MATCH even with limit=2
    no_matches, total = await history.list_records(
        limit=2,
        status=TaskStatus.PENDING_ACTION,
        conflict_type=HistoryConflictType.NO_MATCH,
    )
    assert total == 2
    assert len(no_matches) == 2

    # B17: LIKE wildcard escaping matches literal '%' only
    escaped_rows, escaped_total = await history.list_records(limit=10, search="100%")
    assert escaped_total == 3
    assert all("100%" in r.task_name for r in escaped_rows)

    # B17: CSV includes UTF-8 BOM
    csv_text = await history.export_csv()
    assert csv_text.startswith("\ufeff")

    # B17: >999 fingerprints chunked cleanly without SQLite variable overflow
    fps = [f"fp-{i}" for i in range(1200)]
    found = await history.get_existing_fingerprints(fps)
    assert found == set()

    # B17: cleaner strips newly aligned video extensions
    cleaner = CleanerPlugin()
    for ext in (".mpg", ".mpeg", ".vob", ".3gp", ".bdmv"):
        ctx = cleaner.parse(ParseContext(original_filename=f"MyAnime Ep01{ext}"))
        assert ext.lstrip(".") not in ctx.cleaned_filename.lower()

    # O1: ensure_schema is memoized for the same DB file
    assert history._repo._is_schema_validated() is True


@pytest.mark.asyncio
async def test_b11_b12_b13_rename_collision_journal_quarantine_and_image_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # B11: _resolve_rename_collision strips existing (1) instead of producing (1) (1)
    existing = tmp_path / "Show - S01E01.mkv"
    existing.write_bytes(b"1")
    first_alt = tmp_path / "Show - S01E01 (1).mkv"
    first_alt.write_bytes(b"2")
    resolved = _resolve_rename_collision(first_alt, {first_alt})
    assert resolved.name == "Show - S01E01 (2).mkv"

    # B12: corrupt receipt still fails global scan loudly, but never blocks an unrelated job_id read
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir()
    monkeypatch.setenv("MHTI_FILE_JOURNAL_DIR", str(journal_dir))
    corrupt = journal_dir / "deadbeefdeadbeefdeadbeefdeadbeef.json"
    corrupt.write_text("{truncated", encoding="utf-8")
    token = file_journal.owner.set("job-alive")
    try:
        valid = file_journal.new_record("cloud_copy_pending", key=["u", "f", "p", "n"], before_ids=[])
    finally:
        file_journal.owner.reset(token)

    with pytest.raises(json.JSONDecodeError):
        file_journal.read_records()
    scoped = file_journal.read_records("job-alive")
    assert len(scoped) == 1
    assert scoped[0]["id"] == valid["id"]
    corrupt.unlink()

    # B12: expired >7-day cloud_copy_pending receipt is cleaned up on global startup reconcile
    valid["created"] = time.time_ns() - 8 * 86400 * 1_000_000_000
    file_journal.save(valid)
    await reconcile_file_operations(None)
    assert file_journal.read_records() == []

    # B13: oversized image stream is rejected before buffering unbounded payload
    import server.domain.artifacts.image_service as image_service_module

    cfg_db = tmp_path / "cfg.db"
    await init_db(cfg_db)
    image_service = ImageService(ConfigService(db_path=cfg_db))
    monkeypatch.setattr(image_service_module, "MAX_IMAGE_BYTES", 16)

    class OversizedStream:
        def __init__(self):
            self.status_code = 200
            self.headers = {"content-type": "image/jpeg"}

        def raise_for_status(self) -> None:
            return None

        async def aiter_bytes(self, chunk_size=None):
            yield b"0123456789"
            yield b"0123456789"

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    def fake_stream(self, method, url, **kwargs):
        return OversizedStream()

    monkeypatch.setattr(httpx.AsyncClient, "stream", fake_stream)
    saved = await image_service.download_image(
        "https://image.tmdb.org/t/p/original/test.jpg",
        tmp_path,
        "poster.jpg",
    )
    assert saved.success is False
    assert not (tmp_path / "poster.jpg").exists()


@pytest.mark.asyncio
async def test_b15_o2_o3_o4_scheduler_security_manual_job_list_and_alias_skip(
    temp_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    await init_db(temp_db)
    media_root = tmp_path / "media"
    media_root.mkdir()
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(media_root))

    # B15 & O3: Scheduler validates folder_path and uses lock-free probe when idle
    scheduler = SchedulerService(db_path=temp_db)
    with pytest.raises(PathSecurityError):
        await scheduler.create_task(
            ScheduledTaskCreate(
                name="bad",
                folder_path="/etc/passwd",
                cron_expression="0 * * * *",
            )
        )
    ok_task = await scheduler.create_task(
        ScheduledTaskCreate(
            name="cloud",
            folder_path="/115网盘/Inbox",
            cron_expression="0 * * * *",
        )
    )
    assert len(ok_task.id) == 32
    due = await scheduler._repo.claim_due(datetime(2000, 1, 1))
    assert due is None

    # O2: ManualJobService.list_jobs does not call refresh_progress on settled terminal rows
    manual = ManualJobService(db_path=temp_db)
    job = await manual.create_job(
        ManualJobCreate(scan_path=str(media_root), target_folder=str(media_root))
    )
    await manual.update_job_status(job.id, ManualJobStatus.SUCCESS, dispatched_count=0)
    refresh_spy = AsyncMock(wraps=manual.refresh_progress)
    monkeypatch.setattr(manual, "refresh_progress", refresh_spy)
    rows, total = await manual.list_jobs()
    assert total == 1
    assert len(rows) == 1
    assert refresh_spy.await_count == 0

    # O4: Alias match skips redundant TMDB /search/tv
    tmdb = MagicMock()
    tmdb.search_series_by_api = AsyncMock(
        return_value=TMDBSearchResponse(query="", total_results=0, results=[])
    )
    tmdb.get_series_by_api = AsyncMock(return_value=_sample_series(1001, "Aliased"))
    tmdb.get_season_by_api = AsyncMock(return_value=_sample_season(1))
    alias_svc = MagicMock()
    alias_match = MagicMock()
    alias_match.tmdb_id = 1001
    alias_match.canonical_title = "Aliased"
    alias_match.season = None
    alias_match.episode = None
    alias_svc.lookup = AsyncMock(return_value=alias_match)
    emby = _make_emby_conflict_mock("stop")
    scraper = _make_scraper(temp_db, tmdb, emby=emby, media_alias_service=alias_svc)
    sample_file = media_root / "Aliased S01E01.mkv"
    sample_file.write_bytes(b"video")
    res = await scraper.scrape_file(
        ScrapeRequest(file_path=str(sample_file), output_dir=str(media_root))
    )
    assert res.selected_id == 1001
    assert tmdb.search_series_by_api.await_count == 0
