"""Regression tests for Track 2 main audit fixes (watcher startup, DB pool, replaced jobs, scheduler, aliases, http)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import aiosqlite
import pytest

from server.application.history_service import HistoryService
from server.application.manual_job_service import ManualJobService, _run_manual_job
from server.application.media_alias_service import MediaAliasService
from server.application.scheduler_service import SchedulerService
from server.application.scrape_job_service import ScrapeJobService
from server.application.watcher_service import P115EventStrategy, WatcherService
from server.domain.system.config_service import ConfigService
from server.infrastructure.db.schema import create_all_tables
import httpx
from server.infrastructure import http as http_mod
from server.infrastructure.http import close_http_clients, shared_http_client
from server.infrastructure.repositories.manual_job_repository import ManualJobRepository
from server.models.history import HistoryRecordCreate, TaskSource, TaskStatus
from server.models.manual_job import LinkMode, ManualJobCreate
from server.models.organize import OrganizeConfig, OrganizeMode
from server.models.scheduler import ScheduledTaskCreate, ScheduledTaskUpdate
from server.models.scrape_job import ScrapeJobCreate, ScrapeJobSource, ScrapeJobStatus
from server.models.watcher import WatchedFolder, WatchedFolderCreate, WatcherMode, WatcherStatus


@pytest.mark.asyncio
async def test_watcher_start_isolates_missing_folder_and_keeps_valid_folder_running(tmp_path, monkeypatch):
    """C3: Missing enabled local watched folder must not prevent other valid folders from starting."""
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(tmp_path))
    db_path = tmp_path / "watcher.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()

    valid_dir = tmp_path / "valid"
    valid_dir.mkdir()
    missing_dir = tmp_path / "missing"

    svc = WatcherService(db_path=db_path)
    valid = await svc.create_folder(WatchedFolderCreate(path=str(valid_dir), mode=WatcherMode.COMPAT, enabled=True))
    await svc.create_folder(WatchedFolderCreate(path=str(missing_dir), mode=WatcherMode.COMPAT, enabled=True))

    await svc.start()
    try:
        assert svc._running is True
        assert valid.id in svc._strategies
        assert svc._status == WatcherStatus.ERROR
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_update_on_success_does_not_resurrect_replaced_scrape_jobs(tmp_path, monkeypatch):
    """H9: HistoryRepository.update_on_success must keep superseded replaced scrape_jobs as replaced."""
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(tmp_path))
    monkeypatch.setattr("server.application.scrape_job_service._ensure_worker", lambda: None)
    db_path = tmp_path / "hist.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()

    src = tmp_path / "ep1.mkv"
    src.write_bytes(b"v")
    out = tmp_path / "out"
    out.mkdir()

    jobs = ScrapeJobService(db_path=db_path)
    history = HistoryService(db_path=db_path)

    job1 = await jobs.create_job(ScrapeJobCreate(file_path=str(src), output_dir=str(out)))
    rec = await history.create_record(HistoryRecordCreate(
        task_name="t1", folder_path=str(src), status=TaskStatus.PENDING_ACTION, source=TaskSource.MANUAL,
        total_files=1, success_count=0, failed_count=0, duration_seconds=0.1, scrape_job_id=job1.id,
    ))
    await jobs.update_job(job1.id, status=ScrapeJobStatus.PENDING_ACTION, history_record_id=rec.id)

    job2 = await jobs.create_job(
        ScrapeJobCreate(
            file_path=str(src),
            output_dir=str(out),
            replaces_job_id=job1.id,
            continuation_history_id=rec.id,
        ),
        skip_duplicate_check=True,
    )
    await jobs.update_job(job2.id, history_record_id=rec.id)
    # Claim job2 so history_records.scrape_job_id points to job2
    assert await jobs.claim_job(job2.id) is True

    await history.update_record_on_success(
        rec.id,
        folder_path=f"{src} => {out / 'ep1.mkv'}",
        duration_seconds=1.0,
        title="Show",
    )

    assert (await jobs.get_job(job1.id)).status == ScrapeJobStatus.REPLACED
    assert (await jobs.get_job(job2.id)).status == ScrapeJobStatus.SUCCESS


@pytest.mark.asyncio
async def test_cancel_job_does_not_overwrite_successor_history(tmp_path, monkeypatch):
    """H7/H11: Cancelling an older job must not clobber a history record now owned by a newer job."""
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(tmp_path))
    monkeypatch.setattr("server.application.scrape_job_service._ensure_worker", lambda: None)
    db_path = tmp_path / "cancel.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()

    src = tmp_path / "ep1.mkv"
    src.write_bytes(b"v")
    out = tmp_path / "out"
    out.mkdir()

    jobs = ScrapeJobService(db_path=db_path)
    history = HistoryService(db_path=db_path)

    old_job = await jobs.create_job(ScrapeJobCreate(file_path=str(src), output_dir=str(out)))
    new_job = await jobs.create_job(ScrapeJobCreate(file_path=str(src), output_dir=str(out)), skip_duplicate_check=True)
    rec = await history.create_record(HistoryRecordCreate(
        task_name="t", folder_path=str(src), status=TaskStatus.SUCCESS, source=TaskSource.MANUAL,
        total_files=1, success_count=1, failed_count=0, duration_seconds=0.1, scrape_job_id=new_job.id,
    ))
    await jobs.update_job(old_job.id, status=ScrapeJobStatus.PENDING_ACTION, history_record_id=rec.id)

    await jobs.cancel_job(old_job.id)
    assert (await history.get_record(rec.id)).status == TaskStatus.SUCCESS


@pytest.mark.asyncio
async def test_concurrent_history_insert_produces_unique_display_ids(tmp_path):
    """H11: Concurrent HistoryRepository.insert_record calls produce unique display_ids."""
    db_path = tmp_path / "disp.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()

    svc = HistoryService(db_path=db_path)

    async def insert_one(i: int):
        await svc.create_record(
            HistoryRecordCreate(
                task_name=f"task-{i}",
                folder_path=f"/media/{i}.mkv",
                status=TaskStatus.RUNNING,
                total_files=1,
                success_count=0,
                failed_count=0,
                duration_seconds=0.0,
                source=TaskSource.MANUAL,
            )
        )

    await asyncio.gather(*(insert_one(i) for i in range(10)))
    async with aiosqlite.connect(db_path) as db:
        async with db.execute("SELECT display_id FROM history_records") as cur:
            ids = [row[0] for row in await cur.fetchall()]
    assert len(set(ids)) == 10


@pytest.mark.asyncio
async def test_media_alias_conflict_stays_disabled_on_subsequent_scrape(tmp_path, monkeypatch):
    """H11: A conflicted media alias must not be silently re-enabled on subsequent scrapes of the first TMDB ID."""
    from server.infrastructure.db import connection as db_conn

    db_path = tmp_path / "alias.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()

    monkeypatch.setattr(db_conn, "DATABASE_PATH", db_path)
    if db_conn.DatabaseManager._instance is not None:
        await db_conn.DatabaseManager._instance.close_all()
        db_conn.DatabaseManager._instance = None

    svc = MediaAliasService()
    await svc.remember_confirmed(
        file_path="/media/Ambiguous S01E01.mkv",
        parsed_title="Ambiguous",
        tmdb_id=101,
        season=1,
        episode=1,
        canonical_titles=["Ambiguous"],
    )
    # Conflict with different TMDB ID disables the alias
    await svc.remember_confirmed(
        file_path="/media/Ambiguous S01E02.mkv",
        parsed_title="Ambiguous",
        tmdb_id=202,
        season=1,
        episode=2,
        canonical_titles=["Ambiguous"],
    )
    assert await svc.lookup(file_path="/media/Ambiguous S01E03.mkv", parsed_title="Ambiguous") is None

    # Subsequent scrape of original TMDB ID must NOT re-enable the conflicted alias
    await svc.remember_confirmed(
        file_path="/media/Ambiguous S01E04.mkv",
        parsed_title="Ambiguous",
        tmdb_id=101,
        season=1,
        episode=4,
        canonical_titles=["Ambiguous"],
    )
    assert await svc.lookup(file_path="/media/Ambiguous S01E05.mkv", parsed_title="Ambiguous") is None
    await db_conn.close_database()


@pytest.mark.asyncio
async def test_scheduler_update_timing_clears_stale_retry_state_and_normalizes_115_mode(tmp_path, monkeypatch):
    """H12: Updating schedule timing clears running_for/retry_count; 115->115 normalizes hardlink to COPY."""
    db_path = tmp_path / "sched.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()

    sched = SchedulerService(db_path=db_path)
    task = await sched.create_task(ScheduledTaskCreate(
        name="t1", folder_path="/115网盘/in", cron_expression="*/5 * * * *", enabled=True,
    ))
    now = datetime.now() + timedelta(minutes=10)
    claimed = await sched._repo.claim_due(now)
    assert claimed is not None
    await sched._repo.finish_run(claimed, now, "temporary error")

    row_before = await sched._repo.get_task(task.id)
    assert row_before["running_for"] is not None and row_before["retry_count"] == 1

    await sched.update_task(task.id, ScheduledTaskUpdate(cron_expression="*/10 * * * *"))
    row_after = await sched._repo.get_task(task.id)
    assert row_after["running_for"] is None
    assert row_after["retry_count"] == 0

    # Verify 115->115 dispatch normalizes HARDLINK to COPY
    cfg = ConfigService(db_path=db_path)
    await cfg.save_organize_config(OrganizeConfig(
        organize_dir="/115网盘/out", organize_mode=OrganizeMode.HARDLINK,
    ))
    captured: list[ManualJobCreate] = []

    async def fake_resolve(self, path):
        return "dir-123"

    async def fake_create(self, job):
        captured.append(job)
        return None

    monkeypatch.setattr("server.domain.integration.p115_service.P115Service.resolve_directory_id_by_path", fake_resolve)
    monkeypatch.setattr(ManualJobService, "create_job", fake_create)
    await sched._dispatch({"id": task.id, "folder_path": "/115网盘/in", "running_for": "2026-11-29T10:00:00"})
    assert len(captured) == 1
    assert captured[0].link_mode == LinkMode.COPY


@pytest.mark.asyncio
async def test_manual_job_dispatch_continues_after_single_file_symlink_error(tmp_path, monkeypatch):
    """M5: A single symlink under MOVE mode in a scanned folder must not abort remaining files."""
    monkeypatch.setenv("MHTI_ALLOWED_MEDIA_ROOTS", str(tmp_path))
    monkeypatch.setattr("server.application.manual_job_service._ensure_worker", lambda: None)
    monkeypatch.setattr("server.application.scrape_job_service._ensure_worker", lambda: None)

    db_path = tmp_path / "manual.db"
    async with aiosqlite.connect(db_path) as db:
        await create_all_tables(db)
        await db.commit()

    scan_dir = tmp_path / "scan"
    out_dir = tmp_path / "out"
    scan_dir.mkdir()
    out_dir.mkdir()
    real_vid = scan_dir / "ep1.mkv"
    real_vid.write_bytes(b"x" * 1024)
    target_outside = tmp_path / "other.mkv"
    target_outside.write_bytes(b"y" * 1024)
    sym_vid = scan_dir / "ep2_link.mkv"
    sym_vid.symlink_to(target_outside)

    svc = ManualJobService(db_path=db_path)
    job = await svc.create_job(ManualJobCreate(
        scan_path=str(scan_dir), target_folder=str(out_dir), link_mode=LinkMode.MOVE,
    ))
    await _run_manual_job(svc, job.id)

    scrape_jobs, _ = await ScrapeJobService(db_path=db_path).list_jobs(source=ScrapeJobSource.MANUAL, source_id=job.id)
    assert any(j.file_path == str(real_vid) for j in scrape_jobs)


@pytest.mark.asyncio
async def test_manual_job_repository_custom_ddl_includes_selected_files_and_reuse_key(tmp_path):
    """M7: ManualJobRepository custom DDL creates config_reuse_key and selected_files without needing migration."""
    db_path = tmp_path / "custom_manual.db"
    repo = ManualJobRepository(db_path=db_path)
    job_id = await repo.insert_job(
        ManualJobCreate(scan_path="/media/in", target_folder="/media/out", config_reuse_id="cfg-1"),
        created_at=datetime.now().isoformat(),
        advanced_settings_json=None,
        scan_locator_json=None,
        target_locator_json=None,
        metadata_locator_json=None,
    )
    assert job_id >= 1


@pytest.mark.asyncio
async def test_http_pool_bounds_size_and_blocks_cookie_persistence():
    """M14: shared_http_client bounds cache size and does not persist cookies across requests."""
    await close_http_clients()
    try:
        for i in range(25):
            async with shared_http_client(timeout=float(i + 1)) as client:
                assert client is not None
        loop = asyncio.get_running_loop()
        assert len(http_mod._pools[loop]) <= http_mod.MAX_POOLED_CLIENTS
        async with shared_http_client(timeout=5.0) as client:
            resp = httpx.Response(
                200,
                headers={"set-cookie": "session=secret; Path=/"},
                request=httpx.Request("GET", "https://example.com/"),
            )
            client.cookies.extract_cookies(resp)
            assert len(client.cookies) == 0
    finally:
        await close_http_clients()


def test_p115_event_strategy_bounds_processed_file_ids():
    """M14: P115EventStrategy bounds _processed_file_ids to MAX_PROCESSED_FILE_IDS."""
    folder = WatchedFolder(id="f1", path="/115网盘/in", provider="115", mode=WatcherMode.EVENT)
    strategy = P115EventStrategy(folder, lambda *_: None)
    strategy.MAX_PROCESSED_FILE_IDS = 5
    for i in range(10):
        strategy._remember_processed_file_id(f"fid-{i}")
    assert len(strategy._processed_file_ids) == 5
    assert "fid-0" not in strategy._processed_file_ids
    assert "fid-9" in strategy._processed_file_ids
